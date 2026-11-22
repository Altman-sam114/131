"""Catalog tests use only fake subprocess CLI, fixtures and mocks.

No installed Codex binary is executed, including discovery/version metadata.
"""

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from app.codex_adapter.catalog import (
    AppServerCatalogClient, CatalogError, CatalogService, DiscoveryError,
    SelectedModelUnavailable, build_catalog_context, simulator_catalog,
)


FAKE_CLI = Path(__file__).parent / "fixtures" / "fake_catalog_cli.py"


def example_models():
    return [
        {"id": "claude-display", "model": "route/claude-sonnet", "displayName": "Claude route",
         "isDefault": True, "hidden": False, "supportedReasoningEfforts": [],
         "inputModalities": ["text", "image"], "providerExtension": {"tools": True}},
        {"id": "gemini-display", "model": "route/gemini-flash", "displayName": "Gemini route",
         "isDefault": False, "hidden": False,
         "supportedReasoningEfforts": [{"reasoningEffort": "route-specific", "description": "Provider effort"}],
         "defaultReasoningEffort": "route-specific", "supportedServiceTiers": ["priority"]},
        {"id": "hidden-route", "model": "route/internal", "displayName": "Internal",
         "hidden": True, "isDefault": False, "supportedReasoningEfforts": []},
    ]


class ModelCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.fixture = self.root / "fixture.json"
        self.capture = self.root / "capture.jsonl"
        self.fixture.write_text(json.dumps({"pages": [example_models()[:1], example_models()[1:]]}), encoding="utf-8")
        self.context = build_catalog_context(
            binary=sys.executable, cli_version="fixture-cli 1", host_id="fake-host", os_user="fixture-user",
            codex_home=self.home, cwd=self.workspace,
            env={"FAKE_CATALOG_FIXTURE": str(self.fixture), "FAKE_CATALOG_CAPTURE": str(self.capture),
                 "FAKE_ROUTE": "fixture-route", "PATH": os.environ.get("PATH", "")},
            discovery_argv=[sys.executable, str(FAKE_CLI), "app-server", "--listen", "stdio://"],
            inherit_env=False,
        )
        self.client = AppServerCatalogClient(timeout_seconds=2)

    def tearDown(self):
        self.tmp.cleanup()

    def write_fixture(self, **value):
        self.fixture.write_text(json.dumps(value), encoding="utf-8")

    def captured(self):
        return [json.loads(line) for line in self.capture.read_text(encoding="utf-8").splitlines()]

    def test_handshake_paginates_and_never_creates_a_session(self):
        catalog = CatalogService(discoverer=self.client.discover).get(self.context)
        self.assertEqual([row["id"] for row in catalog["models"]], ["claude-display", "gemini-display"])
        self.assertEqual(catalog["default_model"], "claude-display")
        self.assertEqual(catalog["source"], "model/list")
        rpc = [row for row in self.captured() if row["event"] == "rpc"]
        self.assertEqual([row["method"] for row in rpc], ["initialize", "initialized", "model/list", "model/list"])
        self.assertNotIn("cursor", rpc[2]["params"])
        self.assertEqual(rpc[3]["params"]["cursor"], "1")
        self.assertTrue(rpc[2]["params"]["includeHidden"])
        self.assertNotIn("cwd", rpc[2]["params"])
        self.assertNotIn("id", rpc[1])

    def test_model_fields_and_unknown_provider_capabilities_are_preserved(self):
        catalog = CatalogService(discoverer=self.client.discover).get(self.context)
        claude, gemini = catalog["models"]
        self.assertEqual(claude["model"], "route/claude-sonnet")
        self.assertEqual(claude["efforts"], [])
        self.assertEqual(claude["inputModalities"], ["text", "image"])
        self.assertEqual(claude["providerExtension"], {"tools": True})
        self.assertEqual(gemini["efforts"], ["route-specific"])
        self.assertEqual(gemini["supportedReasoningEfforts"], example_models()[1]["supportedReasoningEfforts"])
        self.assertEqual(gemini["defaultReasoningEffort"], "route-specific")
        self.assertEqual(gemini["supportedServiceTiers"], ["priority"])

    def test_hidden_diagnostics_use_the_same_context_snapshot(self):
        service = CatalogService(discoverer=self.client.discover)
        visible = service.get(self.context)
        all_models = service.get(self.context, include_hidden=True)
        self.assertEqual(len(visible["models"]), 2)
        self.assertEqual(len(all_models["models"]), 3)
        self.assertTrue(all_models["models"][2]["hidden"])
        self.assertEqual(len([row for row in self.captured() if row["event"] == "process"]), 1)

    def test_active_gateway_list_and_switch_follow_effective_codex_config(self):
        requests = []

        class Gateway(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get('Authorization')))
                if self.path == '/unavailable/v1/models':
                    self.send_response(302)
                    self.send_header('Location', '/unexpected')
                    self.end_headers()
                    return
                models = [{'id': 'route/claude-sonnet'}, {'id': 'route/gemini-flash'}]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'data': models}).encode())

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Gateway) as gateway:
            thread = Thread(target=gateway.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{gateway.server_port}'
                config_file = self.home / 'config.toml'
                config_file.write_text('model_provider = "custom"\n')
                context = replace(self.context, env={**self.context.env, 'FIXTURE_GATEWAY_KEY': 'fixture-secret'})
                self.write_fixture(pages=[example_models()], config={
                    'model': 'route/gemini-flash', 'model_provider': 'custom',
                    'model_providers': {'custom': {'base_url': base + '/v1', 'env_key': 'FIXTURE_GATEWAY_KEY'}},
                })
                service = CatalogService(discoverer=self.client.discover)
                result = service.get(context)
                self.assertEqual(result['semantics'], 'provider_catalog')
                self.assertEqual(result['default_model'], 'gemini-display')
                self.assertEqual([m['model'] for m in result['models']], ['route/claude-sonnet', 'route/gemini-flash'])
                self.assertEqual(result['models'][1]['efforts'], ['route-specific'])
                self.assertNotIn('fixture-secret', json.dumps(result))

                config_file.write_text('model_provider = "next"\n')
                self.write_fixture(pages=[example_models()], config={
                    'model': 'new/route', 'model_provider': 'next',
                    'model_providers': {'next': {'base_url': base + '/unavailable/v1'}},
                })
                switched = service.get(context)
                self.assertNotEqual(switched['context_key'], result['context_key'])
                self.assertEqual(switched['default_model'], 'new/route')
                self.assertEqual(switched['warning'], 'provider_catalog_unavailable')
                self.assertEqual(requests, [('/v1/models', 'Bearer fixture-secret'), ('/unavailable/v1/models', None)])
            finally:
                gateway.shutdown()
                thread.join()

    def test_process_inherits_the_same_private_context_and_working_directory(self):
        context = replace(self.context, profile="routed", overrides=("provider=fixture",))
        CatalogService(discoverer=self.client.discover).get(context)
        process = self.captured()[0]
        self.assertEqual(process["cwd"], str(self.workspace))
        self.assertEqual(process["codex_home"], str(self.home))
        self.assertEqual(process["route"], "fixture-route")
        self.assertEqual(process["argv"], ["app-server", "--listen", "stdio://"])

    def test_ttl_and_stale_fallback_keep_original_observation_time(self):
        now, calls = [100.0], []

        def discover(context):
            calls.append(context)
            if len(calls) > 1:
                raise RuntimeError("secret-from-failed-remote")
            return {"models": example_models(), "source": "fixture"}

        service = CatalogService(ttl_seconds=10, discoverer=discover, clock=lambda: now[0])
        first = service.get(self.context)
        now[0] = 109
        self.assertEqual(service.get(self.context)["freshness"], "fresh")
        self.assertEqual(len(calls), 1)
        now[0] = 110
        stale = service.get(self.context)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["observed_at"], first["observed_at"])
        self.assertEqual(stale["models"], first["models"])
        self.assertNotIn("secret", json.dumps(stale))

    def test_failed_first_discovery_is_empty_and_never_fills_official_models(self):
        service = CatalogService(discoverer=lambda context: (_ for _ in ()).throw(RuntimeError("private")))
        result = service.get(self.context)
        self.assertFalse(result["available"])
        self.assertEqual(result["models"], [])
        self.assertIsNone(result["default_model"])
        self.assertEqual(result["source"], "unavailable")
        self.assertEqual(result["freshness"], "unavailable")

    def test_force_refresh_does_not_silently_swap_a_removed_selection(self):
        models = example_models()
        service = CatalogService(discoverer=lambda context: {"models": list(models), "source": "fixture"})
        self.assertEqual(service.resolve(self.context, "claude-display")["model"], "route/claude-sonnet")
        models.pop(0)
        service.refresh(self.context)
        with self.assertRaises(SelectedModelUnavailable):
            service.resolve(self.context, "claude-display")
        self.assertEqual(service.get(self.context)["models"][0]["id"], "gemini-display")

    def test_unknown_capabilities_never_add_effort_or_service_tier(self):
        service = CatalogService(discoverer=lambda context: {"models": example_models(), "source": "fixture"})
        claude = service.resolve(self.context, "claude-display")
        self.assertIsNone(claude["effort"])
        self.assertNotIn("service_tier", claude)
        with self.assertRaisesRegex(CatalogError, "does not advertise"):
            service.resolve(self.context, "claude-display", "high")
        gemini = service.resolve(self.context, "gemini-display", "route-specific")
        self.assertEqual(gemini["effort"], "route-specific")
        self.assertIsNone(service.resolve(self.context, "gemini-display")["effort"])

    def test_manual_model_id_is_explicitly_unverified_and_preserved(self):
        service = CatalogService(discoverer=simulator_catalog)
        with self.assertRaises(SelectedModelUnavailable):
            service.resolve(self.context, "manual/custom")
        result = service.resolve(self.context, "manual/custom", allow_manual=True)
        self.assertEqual(result["model"], "manual/custom")
        self.assertFalse(result["verified"])
        self.assertEqual(result["capabilities"], {})
        self.assertEqual(result["source"], "manual_unverified")

    def test_cache_key_partitions_every_execution_identity_and_configuration(self):
        key = self.context.cache_key()
        variants = [replace(self.context, **changes) for changes in (
            {"host_id": "other-host"}, {"os_user": "other-user"}, {"binary": "/fake/other-cli"},
            {"cli_version": "fixture 2"}, {"codex_home": str(self.root / "other-home")},
            {"cwd": str(self.root)}, {"profile": "other-profile"}, {"overrides": ("provider='other'",)},
            {"auth_identity": "other-account"}, {"route_identity": "other-route"},
            {"env": {**self.context.env, "HTTPS_PROXY": "http://fixture-proxy"}},
            {"execution_target": "worker"}, {"adapter_fingerprint": "remote-config-v2"},
        )]
        self.assertTrue(all(item.cache_key() != key for item in variants))
        self.assertEqual(len({item.cache_key() for item in variants}), len(variants))

    def test_config_content_change_invalidates_without_cross_revision_stale(self):
        config = self.home / "config.toml"
        config.write_text('model_provider = "first"\n')
        calls = []

        def discover(context):
            calls.append(context.cache_key())
            if len(calls) > 1:
                raise RuntimeError("fixture route failure")
            return {"models": example_models(), "source": "fixture"}

        service = CatalogService(discoverer=discover)
        initial = service.get(self.context)
        config.write_text('model_provider = "other"\n')
        changed = service.get(self.context)
        self.assertNotEqual(changed["context_key"], initial["context_key"])
        self.assertEqual(changed["freshness"], "unavailable")
        self.assertEqual(changed["models"], [])

    def test_auth_rotation_never_reuses_another_accounts_snapshot(self):
        auth = self.home / "auth.json"
        auth.write_text('{"token":"first-fixture-secret"}')
        service = CatalogService(discoverer=simulator_catalog)
        first = service.get(self.context)
        auth.write_text('{"token":"other-fixture-secret"}')
        service.discoverer = lambda context: (_ for _ in ()).throw(RuntimeError("fixture auth error"))
        other = service.get(self.context)
        self.assertNotEqual(first["context_key"], other["context_key"])
        self.assertFalse(other["available"])
        self.assertNotIn("fixture-secret", json.dumps(other))

    def test_referenced_catalog_content_change_invalidates_key(self):
        catalog_file = self.home / "models.json"
        catalog_file.write_text('{"models":[]}')
        (self.home / "config.toml").write_text('model_catalog_json = "models.json"\n')
        first = self.context.cache_key()
        catalog_file.write_text('{"models":[{"slug":"fixture"}]}')
        self.assertNotEqual(first, self.context.cache_key())

    def test_project_parent_configuration_and_explicit_extra_file_are_tracked(self):
        project_config = self.root / ".codex"
        project_config.mkdir()
        (project_config / "config.toml").write_text('model_provider="first"')
        extra = self.root / "profile-reference.json"
        extra.write_text("first")
        context = replace(self.context, config_paths=(str(extra),))
        first = context.cache_key()
        extra.write_text("other")
        self.assertNotEqual(context.cache_key(), first)
        second = context.cache_key()
        (project_config / "config.toml").write_text('model_provider="other"')
        self.assertNotEqual(context.cache_key(), second)

    def test_persisted_cache_is_context_bound_and_contains_no_private_context(self):
        db = self.root / "catalog.db"
        private_context = replace(self.context, auth_identity="fixture-identity-secret",
                                  env={**self.context.env, "OPENAI_API_KEY": "fixture-api-secret"},
                                  overrides=('api_key="fixture-override-secret"',))
        service = CatalogService(db, discoverer=simulator_catalog, clock=lambda: 100)
        original = service.get(private_context)
        second = CatalogService(db, discoverer=lambda context: self.fail("Fresh disk cache must avoid discovery"), clock=lambda: 101)
        self.assertEqual(second.get(private_context)["models"], original["models"])
        with sqlite3.connect(db) as connection:
            persisted = repr(connection.execute("SELECT * FROM model_catalog_snapshots").fetchall())
        public = json.dumps(original)
        for secret in ("fixture-api-secret", "fixture-override-secret", "fixture-identity-secret"):
            self.assertNotIn(secret, persisted)
            self.assertNotIn(secret, public)
        other = replace(private_context, auth_identity="another-account")
        second.discoverer = lambda context: (_ for _ in ()).throw(RuntimeError("fixture failure"))
        self.assertFalse(second.get(other)["available"])

    def test_worker_requires_execution_side_discovery_and_never_runs_local_binary(self):
        context = replace(self.context, execution_target="worker", host_id="worker-user-host")
        with patch("app.codex_adapter.catalog.subprocess.Popen") as popen, patch("app.codex_adapter.catalog._file_fingerprint") as fingerprint:
            result = CatalogService().get(context)
            popen.assert_not_called()
            fingerprint.assert_not_called()
        self.assertFalse(result["available"])
        self.assertEqual(result["error"]["code"], "execution_side_discovery_required")
        remote = CatalogService(discoverer=lambda ctx: {"models": example_models(), "source": "worker_fixture"})
        self.assertEqual(remote.get(context)["source"], "worker_fixture")

    def test_simulator_factory_never_executes_a_cli(self):
        with patch("app.codex_adapter.catalog.subprocess.Popen") as popen, patch("app.codex_adapter.catalog.subprocess.run") as run:
            catalog = CatalogService(discoverer=simulator_catalog).get(self.context)
            popen.assert_not_called()
            run.assert_not_called()
        self.assertEqual(catalog["source"], "simulator_fixture")
        self.assertEqual(catalog["default_model"], "simulator")

    def test_unverified_profile_command_fails_before_spawning(self):
        context = replace(self.context, profile="routed", discovery_argv=None)
        with patch("app.codex_adapter.catalog.subprocess.Popen") as popen:
            result = CatalogService().get(context)
            popen.assert_not_called()
        self.assertEqual(result["error"]["code"], "profile_discovery_unconfigured")

    def test_debug_fallback_requires_known_support_and_marks_raw_semantics(self):
        self.write_fixture(mode="unsupported", debug_models={"models": [
            {"slug": "claude-fixture", "display_name": "Claude fixture", "visibility": "list",
             "supported_reasoning_levels": [{"effort": "adaptive", "description": "fixture"}],
             "default_reasoning_level": "adaptive", "extension": 1},
            {"slug": "hidden-fixture", "visibility": "hide"},
        ]})
        context = replace(self.context, debug_models_argv=(sys.executable, str(FAKE_CLI), "debug", "models"))
        result = CatalogService(discoverer=self.client.discover).get(context)
        self.assertEqual(result["source"], "debug models")
        self.assertEqual(result["semantics"], "raw_debug_catalog")
        self.assertIn("differ", result["warning"])
        self.assertEqual([model["id"] for model in result["models"]], ["claude-fixture"])
        self.assertEqual(result["models"][0]["efforts"], ["adaptive"])
        self.assertEqual(result["models"][0]["extension"], 1)
        self.assertIsNone(result["default_model"])
        self.assertEqual(len([row for row in self.captured() if row["event"] == "process"]), 2)

    def test_unsupported_discovery_without_debug_support_stays_unavailable(self):
        self.write_fixture(mode="unsupported")
        result = CatalogService(discoverer=self.client.discover).get(self.context)
        self.assertFalse(result["available"])
        self.assertEqual(result["error"]["code"], "unsupported_protocol")
        self.assertEqual(len([row for row in self.captured() if row["event"] == "process"]), 1)

    def test_auth_rpc_error_never_downgrades_and_never_leaks_stdout_stderr(self):
        self.write_fixture(mode="rpc_error", stderr="secret-from-stderr")
        context = replace(self.context, debug_models_argv=(sys.executable, str(FAKE_CLI), "debug", "models"))
        result = CatalogService(discoverer=self.client.discover).get(context)
        self.assertEqual(result["error"]["rpc_code"], 401)
        self.assertNotIn("secret-from", json.dumps(result))
        self.assertEqual(len([row for row in self.captured() if row["event"] == "process"]), 1)

    def test_bundled_debug_fallback_is_forbidden(self):
        self.write_fixture(mode="unsupported")
        context = replace(self.context, debug_models_argv=(sys.executable, str(FAKE_CLI), "debug", "models", "--bundled"))
        result = CatalogService(discoverer=self.client.discover).get(context)
        self.assertEqual(result["error"]["code"], "bundled_fallback_forbidden")
        self.assertEqual(result["models"], [])

    def test_repeated_cursor_rejects_a_partial_catalog(self):
        self.write_fixture(mode="repeated_cursor", pages=[example_models()])
        result = CatalogService(discoverer=self.client.discover).get(self.context)
        self.assertEqual(result["error"]["code"], "invalid_pagination")
        self.assertEqual(result["models"], [])

    def test_invalid_rpc_does_not_expose_raw_transport_output(self):
        self.write_fixture(mode="invalid_json")
        result = CatalogService(discoverer=self.client.discover).get(self.context)
        self.assertEqual(result["error"]["code"], "invalid_rpc")
        self.assertNotIn("secret-from", json.dumps(result))

    def test_unexpected_server_request_is_never_executed_or_acknowledged(self):
        self.write_fixture(mode="server_request")
        result = CatalogService(discoverer=self.client.discover).get(self.context)
        self.assertEqual(result["error"]["code"], "unexpected_rpc_request")
        self.assertEqual([row["method"] for row in self.captured() if row["event"] == "rpc"], ["initialize", "initialized", "model/list"])

    def test_timeout_stops_the_owned_fake_discovery_process(self):
        self.write_fixture(mode="timeout")
        result = CatalogService(discoverer=AppServerCatalogClient(timeout_seconds=0.15).discover).get(self.context)
        self.assertEqual(result["error"]["code"], "discovery_timeout")
        if os.name != "nt":
            with self.assertRaises(ProcessLookupError):
                os.kill(self.captured()[0]["pid"], 0)

    def test_duplicate_model_identifiers_are_rejected_without_partial_replacement(self):
        duplicate = example_models()[0]
        result = CatalogService(discoverer=lambda context: {"models": [duplicate, duplicate]}).get(self.context)
        self.assertEqual(result["error"]["code"], "duplicate_model")
        self.assertEqual(result["models"], [])

    def test_mapping_context_accepts_execution_adapter_aliases(self):
        data = {"binary_path": sys.executable, "version": "fixture 1", "host_id": "fixture",
                "os_user": "fixture", "codex_home": str(self.home), "cwd": str(self.workspace),
                "environment": {"CODEX_HOME": str(self.home)}, "config_overrides": (),
                "fingerprint": "execution-adapter-fingerprint"}
        result = CatalogService(discoverer=simulator_catalog).get(data)
        self.assertTrue(result["available"])
        self.assertEqual(result["cli_version"], "fixture 1")
        self.assertEqual(result["context"]["host_id"], "fixture")


if __name__ == "__main__":
    unittest.main()
