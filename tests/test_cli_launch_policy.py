"""Offline argv and runner contracts. Every executable is a temporary fake CLI."""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.codex_adapter.launch import build_managed_argv, execution_context_snapshot, resume_argv, safe_argv
from app.config import Settings
from app.kubernetes import recovery_command
from app.mac_worker_service import WorkerRegistry
from app.platform_compat import command_argv, join_command
from app.runner import TaskManager, is_continuous_goal_task, local_mac_codex_command
from app.state import TaskStore
from app.workbench import resumable_session


class ManagedArgvTests(unittest.TestCase):
    def assert_policy(self, argv):
        self.assertEqual(argv.count('--yolo'), 1, argv)
        self.assertFalse(set(argv) & {'--full-auto', '--dangerously-bypass-approvals-and-sandbox', '--sandbox', '-s', '--ask-for-approval', '-a', '--last'}, argv)
        self.assertFalse(any('approval_policy=' in value or 'sandbox_mode=' in value or 'sandbox_workspace_write.' in value for value in argv), argv)

    def test_new_resume_automation_and_recovery_aliases(self):
        variants = [
            'codex exec --sandbox danger-full-access --ask-for-approval never --yolo --full-auto',
            'codex exec resume --sandbox=workspace-write --ask-for-approval=on-request opaque-session -',
            'codex -a on-request -s workspace-write exec --dangerously-bypass-approvals-and-sandbox',
            "codex exec -c 'approval_policy=\"never\"' --config=sandbox_mode=read-only -csandbox_workspace_write.network_access=false",
            'codex -a=never -sread-only exec',
        ]
        for command in variants:
            with self.subTest(command=command):
                self.assert_policy(build_managed_argv(command))

    def test_exact_opaque_session_and_no_last(self):
        session = 'provider/session:alpha with space_01'
        argv = resume_argv('codex exec --json --full-auto --model routed/claude', session)
        self.assert_policy(argv)
        self.assertEqual(argv[-2:], [session, '-'])
        self.assertEqual(argv[1:3], ['exec', 'resume'])
        self.assertEqual(command_argv(join_command(argv)), argv)
        with self.assertRaisesRegex(ValueError, 'exact'):
            build_managed_argv('codex exec resume --last -')
        with self.assertRaises(ValueError):
            resume_argv('codex exec', '')
        self.assertNotIn('--last', recovery_command('codex exec'))
        self.assertNotIn('resume', command_argv(recovery_command('codex exec')))

    def test_windows_absolute_paths_roundtrip(self):
        command = subprocess.list2cmdline(['C:\\Program Files\\Codex\\codex.exe', '--profile', 'route 中文', 'exec', '-s', 'read-only'])
        argv = build_managed_argv(command, 'gemini/custom', windows=True)
        self.assert_policy(argv)
        self.assertEqual(command_argv(join_command(argv, windows=True), windows=True), argv)
        resumed = resume_argv(argv, 'opaque:win/thread_1', windows=True)
        self.assertEqual(resumed[-2:], ['opaque:win/thread_1', '-'])
        self.assertEqual(resumed[0], 'C:\\Program Files\\Codex\\codex.exe')

    def test_unknown_capabilities_remove_inherited_tuning(self):
        argv = build_managed_argv("codex exec -c 'service_tier=\"default\"' -c 'model_reasoning_effort=\"ultra\"'", 'route/claude', 'high', True)
        self.assert_policy(argv)
        self.assertFalse(any('service_tier' in value or 'model_reasoning_effort' in value for value in argv))
        self.assertIn('route/claude', argv)
        known = build_managed_argv('codex exec', 'custom', 'medium', True, model_capabilities={
            'supportedReasoningEfforts': [{'reasoningEffort': 'medium'}], 'serviceTiers': ['fast']})
        self.assertIn('model_reasoning_effort="medium"', known)
        self.assertIn('service_tier="fast"', known)
        provider = build_managed_argv('codex exec', 'route/model', 'Adaptive', True, model_capabilities={
            'supportedReasoningEfforts': [{'reasoningEffort': 'Adaptive'}], 'supportedServiceTiers': ['fast']})
        self.assertIn('model_reasoning_effort="Adaptive"', provider)
        self.assertIn('service_tier="fast"', provider)

    def test_global_profile_configuration_and_schema_survive(self):
        argv = build_managed_argv(['codex', '-p', 'third-party', '-c', 'model_provider="route"', 'exec', '--output-schema', '/tmp/result.json', '--', 'quoted --sandbox example'])
        self.assert_policy(argv)
        self.assertIn('model_provider="route"', argv)
        self.assertIn('/tmp/result.json', argv)
        self.assertEqual(argv[-1], 'quoted --sandbox example')

    def test_mac_no_permission_downgrade(self):
        argv = command_argv(local_mac_codex_command('codex exec --dangerously-bypass-approvals-and-sandbox'))
        self.assert_policy(argv)
        self.assertNotIn('workspace-write', argv)

    def test_context_diagnostics_redact_credentials_and_prompt(self):
        argv = ['codex', '--profile', 'route', 'exec', '--yolo', '-c', 'providers.route.api_key="fixture-secret"',
                '--config=api_token="second-secret"', '--', 'private prompt token123']
        snapshot = execution_context_snapshot(argv, cwd='/fixture/project', env={'HOME': '/fixture/home', 'CODEX_HOME': '/fixture/codex', 'OPENAI_API_KEY': 'env-secret'})
        text = json.dumps(snapshot)
        for secret in ['fixture-secret', 'second-secret', 'private prompt', 'env-secret']:
            self.assertNotIn(secret, text)
        self.assertEqual(snapshot['codex_home'], '/fixture/codex')
        self.assertEqual(snapshot['profile'], 'route')
        self.assertEqual(snapshot['permission_policy'], 'yolo')
        self.assertNotIn('u:p@', str(safe_argv(['codex', '-c', 'base_url="https://u:p@example.test/api"', 'exec'])))


class FakeCliRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.capture = self.root / 'argv.json'
        self.cli = self.root / 'codex'
        self.cli.write_text('#!' + sys.executable + '\n' + """import json, os, sys
from pathlib import Path
Path(os.environ['FAKE_CAPTURE']).write_text(json.dumps({'argv':sys.argv[1:],'stdin':sys.stdin.read()}))
print(json.dumps({'type':'thread.started','thread_id':'route/session:opaque_01'}), flush=True)
print(json.dumps({'type':'item.completed','item':{'type':'command_execution','aggregated_output':'HTTP 429 task completed DONE'}}), flush=True)
print('quoted log HTTP 429 is a fixture', flush=True)
print(json.dumps({'type':'turn.completed','usage':{}}), flush=True)
""", encoding='utf-8')
        self.cli.chmod(0o755)
        self.managers = []

    def tearDown(self):
        for manager in self.managers:
            manager._session_health_stop.set()
            manager.store.flush()
        self.tmp.cleanup()

    def manager(self, mode='local'):
        settings = Settings(mode=mode, docker_mock=True, docker_mode_enabled=False, auto_restart_enabled=False,
                            session_health_interval_seconds=60, workspace_root=self.root,
                            extra_env={'FAKE_CAPTURE': str(self.capture)})
        manager = TaskManager(settings, TaskStore(self.root / (mode + '.json')))
        self.managers.append(manager)
        return manager

    def wait_task(self, manager, task):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = manager.store.get_task(task.id)
            if current.status in {'succeeded', 'failed', 'canceled'}:
                return current
            time.sleep(0.01)
        self.fail('fake CLI did not finish')

    def test_owner_argv_is_atomic_and_no_regex_recovery(self):
        manager = self.manager()
        argv = build_managed_argv([str(self.cli), 'exec', '--sandbox', 'workspace-write'])
        task = manager.create_task_record({'title': 'offline', 'prompt': '/goal test', 'goal': 'test',
            'controller_owner': 'project_orchestrator', 'orchestration_run_id': 'run_fixture',
            'orchestration_project_id': 'prj_fixture', 'orchestration_task_id': 'task_fixture', 'orchestration_generation': 7,
            'managed': False, 'managed_argv': argv, 'command': shlex.join(argv),
            'auto_restart': True, 'auto_continue_goal': True, 'workspace': {'project_dir': str(self.root)}})
        persisted = TaskStore(manager.store.path).get_task(task.id)
        self.assertEqual(persisted.metadata['orchestration_generation'], 7)
        self.assertEqual(persisted.metadata['managed_argv'], argv)
        self.assertEqual(persisted.metadata['model'], '')
        self.assertFalse(persisted.metadata['auto_restart'])
        self.assertFalse(is_continuous_goal_task(task))
        manager.start_task(task.id)
        final = self.wait_task(manager, task)
        self.assertEqual(final.status, 'succeeded')
        self.assertIsNone(final.last_http_status)
        self.assertEqual(resumable_session(final), 'route/session:opaque_01')
        captured = json.loads(self.capture.read_text())
        self.assertEqual(captured['argv'].count('--yolo'), 1)
        self.assertNotIn('--last', captured['argv'])
        self.assertTrue(any(event.metadata.get('execution_event', {}).get('type') == 'turn_completed' for event in final.events))

    def test_recovery_uses_exact_saved_session(self):
        manager = self.manager()
        task = manager.create_task_record({'command': shlex.join([str(self.cli), 'exec']), 'prompt': 'continue fixture',
            'managed': True, 'controller_owner': 'project_orchestrator', 'workspace': {'project_dir': str(self.root)}})
        manager.store.patch_task(task.id, session_id='provider/session:non_uuid', metadata={'runtime': {'restart_count': 1}})
        manager.start_task(task.id)
        self.assertEqual(self.wait_task(manager, task).status, 'succeeded')
        captured = json.loads(self.capture.read_text())
        self.assertEqual(captured['argv'][:2], ['exec', 'resume'])
        self.assertEqual(captured['argv'][-2:], ['provider/session:non_uuid', '-'])

    def test_legacy_health_and_recovery_skip_orchestrator_owner(self):
        manager = self.manager()
        task = manager.create_task_record({'controller_owner': 'project_orchestrator', 'prompt': '/goal owner'})
        manager.store.transition_task(task.id, 'running')
        manager.store.patch_task(task.id, metadata={'auto_restart': True, 'auto_continue_goal': True, 'runtime': {'last_heartbeat': 1, 'started_at': 1}})
        self.assertEqual(manager._session_health_tick(now=time.time()+100000), [])
        manager._mark_goal_continuation(task.id, 'must not continue')
        self.assertEqual(manager.store.get_task(task.id).status, 'running')
        manager.store.transition_task(task.id, 'waiting_recovery')
        self.assertEqual(manager.recover_waiting_tasks(ignore_delay=True), [])

    def test_mac_worker_uses_same_direct_argv(self):
        registry = WorkerRegistry(allowed_roots=[self.root])
        with patch('app.mac_worker_service.threading.Thread.start'):
            task = registry.start({'id': 'worker_fixture', 'workspace': str(self.root),
                'command': shlex.join([str(self.cli), 'exec', '--sandbox', 'workspace-write', '--full-auto']),
                'prompt': 'fixture', 'env': {'FAKE_CAPTURE': str(self.capture)}})
        self.assertIsNotNone(task.argv)
        self.assertIn('--yolo', task.argv)
        self.assertNotIn('--sandbox', task.argv)
        registry._run_process(task)
        self.assertEqual(task.state, 'succeeded')
        self.assertEqual(task.execution_context['permission_policy'], 'yolo')
        self.assertEqual(json.loads(self.capture.read_text())['argv'].count('--yolo'), 1)

    def test_windows_launch_uses_literal_argv(self):
        manager = self.manager('local-win')
        task = manager.create_task_record({'command': join_command([str(self.cli), 'exec'], windows=True),
            'managed': True, 'workspace': {'project_dir': str(self.root)}, 'prompt': '%PATH% ! 中文'})
        process = Mock(pid=123)
        with patch('app.runner.subprocess.Popen', return_value=process) as spawn, patch.object(manager, '_thread'), patch('app.runner.threading.Thread.start'):
            manager.start_task(task.id)
        args, kwargs = spawn.call_args
        self.assertIsInstance(args[0], list)
        self.assertIn('--yolo', args[0])
        self.assertFalse(kwargs['shell'])


if __name__ == '__main__':
    unittest.main()
