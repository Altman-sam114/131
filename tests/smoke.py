from __future__ import annotations

import sys
import subprocess
import json
import tempfile
import urllib.request
import urllib.error
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings
from app.kubernetes import build_pod_manifest, parse_proc_net_dev, recovery_command
from app.runner import TaskManager, detect_goal_resume_required, detect_http_status, detect_recoverable_error, detect_retry_after, detect_stale_goal, managed_codex_command
from app.mac_worker import MacWorkerClient, MacWorkerError
from app.mac_worker_service import WorkerRegistry, create_worker_server
from app.session_policy import SessionHealthPolicy, detect_completion_signal, detect_text_anomaly, incremental_log_lines
from app.server import ControlPlane, collect_metrics, create_server, load_ui_settings, parse_proc_diskstats
from app.state import TaskStore


def wait_for(store: TaskStore, task_id: str, statuses: set[str], timeout: float = 5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = store.get_task(task_id)
        if task.status in statuses:
            return task
        time.sleep(0.1)
    return store.get_task(task_id)




class FakePendingKubectl:
    def inspect_task(self, pod_name):
        return {
            'spec': {},
            'status': {
                'phase': 'Pending',
                'conditions': [
                    {'type': 'PodScheduled', 'status': 'False', 'reason': 'Unschedulable', 'message': '0/1 nodes are available'},
                ],
                'containerStatuses': [],
            },
        }

    def logs(self, pod_name, tail=100):
        return ''

    def read_pod_traffic(self, pod_name):
        return None

class FakeMissingKubectl:
    def inspect_task(self, pod_name):
        return {'missing': True, 'error': 'pod not found'}

    def logs(self, pod_name, tail=100):
        return ''

    def read_pod_traffic(self, pod_name):
        return None

class FakeTerminatedKubectl:
    def __init__(self):
        self.deleted = False

    def inspect_task(self, pod_name):
        return {
            'spec': {'nodeName': 'node-a'},
            'status': {
                'phase': 'Failed',
                'containerStatuses': [{'state': {'terminated': {'exitCode': 137}}}],
            },
        }

    def logs(self, pod_name, tail=100):
        return 'ERROR: Reconnecting... 1/5'

    def delete_task(self, pod_name):
        self.deleted = True
        return 'deleted'

    def read_pod_traffic(self, pod_name):
        return None


class FakeSucceededGoalKubectl:
    def __init__(self):
        self.deleted = False

    def inspect_task(self, pod_name):
        return {
            'spec': {'nodeName': 'node-a'},
            'status': {
                'phase': 'Succeeded',
                'containerStatuses': [{'state': {'terminated': {'exitCode': 0}}}],
            },
        }

    def logs(self, pod_name, tail=100):
        return 'session_id=goal-session\n目标用量：123'

    def delete_task(self, pod_name):
        self.deleted = True
        return 'deleted'

    def read_pod_traffic(self, pod_name):
        return None


class FakeSucceededStaleGoalKubectl(FakeSucceededGoalKubectl):
    def logs(self, pod_name, tail=100):
        return 'session_id=goal-session\n如果要继续下一轮迭代，请新建一个目标或直接给我下一项任务。'


class FakeRunningStaleGoalKubectl(FakeSucceededGoalKubectl):
    def inspect_task(self, pod_name):
        return {
            'spec': {'nodeName': 'node-a'},
            'status': {
                'phase': 'Running',
                'containerStatuses': [],
            },
        }

    def logs(self, pod_name, tail=100):
        return 'session_id=goal-session\nThis goal is complete. Please create a new goal.'


class FakeStartRecoverableKubectl:
    def apply_task(self, task):
        raise RuntimeError('HTTP/2 429 Too Many Requests')


class FakeKubectl:
    def __init__(self):
        self.logs_text = 'HTTP 503 Retry-After: 7 session_id=fake-session'
        self.traffic_called = False
        self.deleted = False

    def apply_task(self, task):
        return 'fake-pod', 'pod/fake-pod created'

    def delete_task(self, pod_name):
        self.deleted = True
        return 'deleted'

    def inspect_task(self, pod_name):
        return {
            'spec': {'nodeName': 'node-a'},
            'status': {
                'phase': 'Running',
                'containerStatuses': [{'restartCount': 0, 'state': {'running': {}}}],
            },
        }

    def logs(self, pod_name, tail=100):
        return self.logs_text

    def read_pod_traffic(self, pod_name):
        self.traffic_called = True
        return 111, 222


def test_simulator_and_manifest() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='simulator')
        settings.node_selector.update({'pool': 'codex'})
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        workspace = Path(tmp) / 'workspace'
        ok = manager.create_and_start({
            'title': 'ok-task',
            'prompt': 'hello',
            'command': 'codex --disable plugin_sharing',
            'network': {'mode': 'cluster'},
            'node': {'selector': {'disk': 'fast'}},
            'codex_config': {'enabled': True, 'source_path': '/tmp/.codex', 'mount_path': '/root/.codex'},
            'workspace': {'project_dir': str(workspace), 'mount_path': '/workspace'},
        })
        bad = manager.create_and_start({
            'title': 'rate-task',
            'prompt': 'please simulate 429',
            'command': 'codex --disable plugin_sharing',
            'network': {'mode': 'proxy', 'proxy': 'http://proxy:8080'},
        })
        ok_detail = wait_for(store, ok.id, {'succeeded', 'failed'})
        bad_detail = wait_for(store, bad.id, {'waiting_recovery', 'failed'})
        assert ok_detail.status == 'succeeded', ok_detail.to_dict()
        assert ok_detail.session_id, ok_detail.to_dict()
        assert ok_detail.metadata['runtime']['traffic_rx_bytes'] > 0, ok_detail.metadata
        assert ok_detail.metadata['runtime']['exit_code'] == 0, ok_detail.metadata
        assert bad_detail.status == 'waiting_recovery', bad_detail.to_dict()
        assert bad_detail.last_http_status == 429, bad_detail.to_dict()
        assert bad_detail.metadata['runtime']['waiting_recovery'] is True
        assert bad_detail.metadata['runtime']['last_recoverable_http_status'] == 429
        manifest = build_pod_manifest(ok_detail, settings)
        assert manifest['spec']['nodeSelector'] == {'pool': 'codex', 'disk': 'fast'}
        assert manifest['spec']['containers'][0]['workingDir'] == '/workspace'
        env = {item['name']: item['value'] for item in manifest['spec']['containers'][0]['env']}
        assert env.get('CODEX_HOME') == '/workspace/.codex-runtime'
        assert env.get('CODEX_CONFIG_SOURCE_DIR') == '/codex-config-source'
        assert any(item['name'] == 'task-workspace' for item in manifest['spec']['volumes'])
        assert 'HTTP_PROXY' in manager.manifest_for(bad.id)

        settings.runner_host_network = True
        host_manifest = build_pod_manifest(ok_detail, settings)
        assert host_manifest['spec']['hostNetwork'] is True
        assert host_manifest['spec']['dnsPolicy'] == 'ClusterFirstWithHostNet'


def test_local_mac_worker_and_webui_chain() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        root = Path(tmp)
        workspace = root / 'workspaces'
        workspace.mkdir()
        desktop = root / 'Desktop'
        desktop.mkdir()
        existing_local = desktop / 'existing-codex-project'
        existing_local.mkdir()
        socket_path = root / 'worker.sock'
        token = 'test-worker-token'
        worker = create_worker_server(str(socket_path), WorkerRegistry(mock=True, allowed_roots=[workspace, desktop]), token)
        worker_thread = threading.Thread(target=worker.serve_forever, daemon=True)
        worker_thread.start()
        try:
            client = MacWorkerClient(socket_path, token=token)
            health = client.health()
            assert health['ok'] is True and health['mock'] is True
            try:
                MacWorkerClient(socket_path, token='wrong').health()
            except MacWorkerError as exc:
                assert 'invalid worker token' in str(exc)
            else:
                raise AssertionError('worker token should be required')
            outside = root / 'outside'
            outside.mkdir()
            try:
                client.start({'id': 'outside-root', 'title': 'outside', 'prompt': 'x', 'command': 'true', 'workspace': str(outside)})
            except MacWorkerError as exc:
                assert 'outside worker allowed roots' in str(exc)
            else:
                raise AssertionError('worker should reject a workspace outside allowed roots')

            settings = Settings(
                mode='local-mac',
                host='127.0.0.1',
                port=0,
                workspace_root=workspace,
                docker_mode_enabled=False,
                mac_worker_socket=socket_path,
                mac_worker_token=token,
                mac_worker_poll_interval=0.02,
                local_folder_roots=[desktop],
            )
            store = TaskStore(root / 'manager-tasks.json')
            manager = TaskManager(settings, store)
            success_dir = workspace / 'success'
            success_dir.mkdir()
            success = manager.create_and_start({'title': 'mac-success', 'prompt': 'hello', 'workspace': {'project_dir': str(success_dir)}})
            success = wait_for(store, success.id, {'succeeded', 'failed'}, timeout=3)
            assert success.status == 'succeeded', success.to_dict()
            assert success.session_id and success.metadata['runtime']['backend'] == 'local-mac'
            assert '--yolo' in success.metadata['command']
            assert '--sandbox' not in success.metadata['command']
            assert 'danger-full-access' not in success.metadata['command']
            assert success.metadata['runtime']['exit_code'] == 0
            assert any('mock task completed' in event.message for event in success.events)

            rate_dir = workspace / 'rate'
            rate_dir.mkdir()
            rate = manager.create_and_start({'title': 'mac-rate', 'prompt': 'simulate 429', 'recover_delay_seconds': 1, 'workspace': {'project_dir': str(rate_dir)}})
            rate = wait_for(store, rate.id, {'waiting_recovery', 'failed'}, timeout=3)
            assert rate.status == 'waiting_recovery', rate.to_dict()
            assert rate.last_http_status == 429
            assert rate.metadata['runtime']['waiting_recovery'] is True
            store.patch_task(rate.id, metadata={'runtime': {'next_retry_at': 0}})
            assert manager.recover_waiting_tasks()
            recovered_rate = wait_for(store, rate.id, {'succeeded', 'failed', 'waiting_recovery'}, timeout=3)
            if recovered_rate.status == 'waiting_recovery':
                recovered_rate = wait_for(store, rate.id, {'succeeded', 'failed'}, timeout=3)
            assert recovered_rate.status == 'succeeded', recovered_rate.to_dict()
            assert recovered_rate.metadata['runtime']['restart_count'] == 1

            goal_dir = workspace / 'goal'
            goal_dir.mkdir()
            goal = manager.create_and_start({'title': 'mac-goal', 'prompt': '/goal continue work', 'workspace': {'project_dir': str(goal_dir)}})
            goal = wait_for(store, goal.id, {'waiting_recovery', 'failed'}, timeout=3)
            assert goal.status == 'waiting_recovery'
            assert goal.metadata['runtime']['continuation_count'] == 1

            stop_dir = workspace / 'stop'
            stop_dir.mkdir()
            stopped = manager.create_and_start({'title': 'mac-stop', 'prompt': 'hello', 'workspace': {'project_dir': str(stop_dir)}})
            stopped = manager.stop_task(stopped.id, reason='test')
            assert stopped.status == 'canceled'

            from app import config as config_module
            old_tasks_file = config_module.TASKS_FILE
            old_settings_file = config_module.SETTINGS_FILE
            from app import server as server_module
            old_choose_macos_folder = server_module.choose_macos_folder
            config_module.TASKS_FILE = root / 'api-tasks.json'
            config_module.SETTINGS_FILE = root / 'api-settings.json'
            api_server = None
            try:
                api_server = create_server(settings)
                api_thread = threading.Thread(target=api_server.serve_forever, daemon=True)
                api_thread.start()
                base = f'http://127.0.0.1:{api_server.server_address[1]}'
                cfg = http_json(base, '/api/config')
                assert cfg['mode'] == 'local-mac'
                assert '--yolo' in cfg['default_command']
                assert '--sandbox' not in cfg['default_command']
                assert 'danger-full-access' not in cfg['default_command']
                assert cfg['mac_worker']['ok'] is True and cfg['mac_worker']['mock'] is True
                assert cfg['mac_worker']['api_version'] == 2
                assert cfg['mac_worker']['supports_dynamic_roots'] is True
                assert cfg['mac_worker']['upgrade_required'] is False
                worker_status = http_json(base, '/api/mac-worker')['worker']
                assert worker_status['ok'] is True
                original_allow_root = api_server.control.manager._mac_worker.allow_root
                server_module.choose_macos_folder = lambda: existing_local.resolve()
                api_server.control.manager._mac_worker.allow_root = lambda path: (_ for _ in ()).throw(AssertionError('already-authorized Desktop folder must not call /v1/roots'))
                desktop_chosen = http_json(base, '/api/local-folders/choose', 'POST', {})
                assert desktop_chosen['paths'] == [str(existing_local.resolve())]
                api_server.control.manager._mac_worker.allow_root = original_allow_root

                server_module.choose_macos_folder = lambda: [outside.resolve(), existing_local.resolve()]
                chosen = http_json(base, '/api/local-folders/choose', 'POST', {})
                assert Path(chosen['path']) == outside.resolve()
                assert chosen['paths'] == [str(outside.resolve()), str(existing_local.resolve())]
                assert outside.resolve() in worker.registry.allowed_roots
                chosen_import = http_json(base, '/api/tasks/import-local', 'POST', {'project_dir': str(outside), 'session_id': 'fixture-outside-session'})['task']
                assert Path(chosen_import['metadata']['workspace']['project_dir']) == outside.resolve()

                legacy_folder = root / 'legacy-worker-folder'
                legacy_folder.mkdir()
                server_module.choose_macos_folder = lambda: [legacy_folder.resolve()]
                api_server.control.manager._mac_worker.allow_root = lambda path: (_ for _ in ()).throw(MacWorkerError('not found'))
                try:
                    http_json(base, '/api/local-folders/choose', 'POST', {})
                except urllib.error.HTTPError as exc:
                    assert exc.code == 409
                    assert '版本过旧' in exc.read().decode('utf-8')
                else:
                    raise AssertionError('legacy mac worker must require an upgrade for a new root')
                assert http_json(base, '/api/mac-worker')['worker']['upgrade_required'] is True
                api_server.control.manager._mac_worker.allow_root = original_allow_root

                scheduler = http_json(base, '/api/scheduler-mode', 'POST', {'mode': 'beast'})
                assert scheduler['mode'] == 'beast' and scheduler['throughput']['beast_mode'] is True
                assert scheduler['recovery_scheduler']['cwnd'] == scheduler['recovery_scheduler']['max_window']
                scheduler = http_json(base, '/api/scheduler-mode', 'POST', {'mode': 'normal'})
                assert scheduler['mode'] == 'normal' and scheduler['throughput']['beast_mode'] is False
                assert scheduler['recovery_scheduler']['cwnd'] == 1
                api_task = http_json(base, '/api/tasks', 'POST', {'title': 'webui-mac-task', 'prompt': 'hello'})['task']
                deadline = time.time() + 3
                while time.time() < deadline:
                    api_task = http_json(base, f"/api/tasks/{api_task['id']}")['task']
                    if api_task['status'] in {'succeeded', 'failed'}:
                        break
                    time.sleep(0.05)
                assert api_task['status'] == 'succeeded', api_task
                assert api_task['metadata']['runtime']['backend'] == 'local-mac'

                local_dirs = http_json(base, '/api/local-folders')
                assert Path(local_dirs['root']) == desktop.resolve()
                assert any(Path(item['path']) == existing_local.resolve() for item in local_dirs['dirs'])
                try:
                    http_json(base, '/api/tasks', 'POST', {
                        'title': 'ordinary-outside-workspace',
                        'prompt': 'hello',
                        'start_immediately': False,
                        'workspace': {'project_dir': str(existing_local), 'auto_create': False},
                    })
                except urllib.error.HTTPError as exc:
                    assert exc.code == 400
                else:
                    raise AssertionError('ordinary task must retain workspace isolation')
                imported = http_json(base, '/api/tasks/import-local', 'POST', {
                    'project_dir': str(existing_local),
                    'model': 'gpt-5.6-luna',
                    'reasoning_effort': 'low',
                    'session_id': 'fixture-import-session',
                    'fast_mode': True,
                })['task']
                assert imported['prompt'] == '/goal resume'
                assert imported['metadata']['imported_local_task'] is True
                assert imported['metadata']['resume_latest'] is True
                assert Path(imported['metadata']['local_source_path']) == existing_local.resolve()
                assert Path(imported['metadata']['workspace']['project_dir']) == existing_local.resolve()
                assert 'exec resume' in imported['metadata']['command'] and '--last' not in imported['metadata']['command']
                assert 'fixture-import-session' in imported['metadata']['command']
                assert 'gpt-5.6-luna' in imported['metadata']['command']
                assert 'model_reasoning_effort=' not in imported['metadata']['command']
                assert 'service_tier=' not in imported['metadata']['command']
                deadline = time.time() + 3
                while time.time() < deadline:
                    imported = http_json(base, f"/api/tasks/{imported['id']}")['task']
                    if imported['status'] in {'waiting_recovery', 'failed'}:
                        break
                    time.sleep(0.05)
                assert imported['status'] == 'waiting_recovery', imported
                assert imported['metadata']['runtime']['continuation_count'] == 1
                assert Path(worker.registry.tasks[imported['id']].workspace) == existing_local.resolve()
                assert worker.registry.tasks[imported['id']].stdin_text == '/goal resume'
                assert any(event['type'] == 'input' and event['message'] == '/goal resume' for event in imported['events'])

                new_session_dir = desktop / 'new-local-session'
                new_session_dir.mkdir()
                new_session = http_json(base, '/api/tasks/import-local', 'POST', {
                    'project_dir': str(new_session_dir),
                    'session_mode': 'new',
                    'prompt': 'build a fresh local task',
                })['task']
                assert new_session['prompt'] == 'build a fresh local task'
                assert new_session['metadata']['resume_latest'] is False
                assert new_session['metadata']['local_session_mode'] == 'new'
                assert 'exec resume' not in new_session['metadata']['command']
                deadline = time.time() + 3
                while time.time() < deadline:
                    new_session = http_json(base, f"/api/tasks/{new_session['id']}")['task']
                    if new_session['status'] in {'succeeded', 'failed'}:
                        break
                    time.sleep(0.05)
                assert new_session['status'] == 'succeeded', new_session
                assert worker.registry.tasks[new_session['id']].stdin_text == '/goal build a fresh local task'
                assert Path(worker.registry.tasks[new_session['id']].workspace) == new_session_dir.resolve()
                try:
                    http_json(base, '/api/tasks/import-local', 'POST', {
                        'project_dir': str(new_session_dir),
                        'session_mode': 'new',
                        'prompt': '',
                    })
                except urllib.error.HTTPError as exc:
                    assert exc.code == 400
                else:
                    raise AssertionError('new local session must require a prompt')
                try:
                    http_json(base, '/api/tasks/import-local', 'POST', {'project_dir': str(workspace)})
                except urllib.error.HTTPError as exc:
                    assert exc.code == 400
                else:
                    raise AssertionError('local import must reject folders outside configured roots')

                api_rate = http_json(base, '/api/tasks', 'POST', {'title': 'webui-mac-rate', 'prompt': 'simulate 503'})['task']
                deadline = time.time() + 3
                while time.time() < deadline:
                    api_rate = http_json(base, f"/api/tasks/{api_rate['id']}")['task']
                    if api_rate['status'] == 'waiting_recovery':
                        break
                    time.sleep(0.05)
                assert api_rate['status'] == 'waiting_recovery', api_rate
                control = api_server.control
                control.store.patch_task(api_rate['id'], metadata={'runtime': {'next_retry_at': 0}})
                control.ui_settings['recovery_backoff_seconds'] = 0
                control.ui_settings['recovery_confirm_seconds'] = 0
                control.recovery_scheduler['pause_until'] = 0
                control._recovery_tick()
                control.recovery_scheduler['pause_until'] = 0
                control._recovery_tick()
                deadline = time.time() + 3
                while time.time() < deadline:
                    api_rate = http_json(base, f"/api/tasks/{api_rate['id']}")['task']
                    if api_rate['status'] in {'succeeded', 'failed'}:
                        break
                    time.sleep(0.05)
                assert api_rate['status'] == 'succeeded', api_rate
                assert api_rate['metadata']['runtime']['restart_count'] == 1
            finally:
                if api_server is not None:
                    api_server.shutdown()
                    api_server.server_close()
                config_module.TASKS_FILE = old_tasks_file
                config_module.SETTINGS_FILE = old_settings_file
                server_module.choose_macos_folder = old_choose_macos_folder
        finally:
            worker.shutdown()
            worker.server_close()
            socket_path.unlink(missing_ok=True)


def test_local_mac_native_worker_process_without_api() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        root = Path(tmp)
        workspace = root / 'workspace'
        workspace.mkdir()
        socket_path = root / 'native-worker.sock'
        worker = create_worker_server(str(socket_path), WorkerRegistry(mock=False, allowed_roots=[workspace]))
        thread = threading.Thread(target=worker.serve_forever, daemon=True)
        thread.start()
        try:
            client = MacWorkerClient(socket_path)
            started = client.start({
                'id': 'native-process',
                'title': 'native process',
                'prompt': 'unused',
                'command': "printf 'session_id=native-session\\nnative worker ok\\n'",
                'workspace': str(workspace),
                'env': {'LOCAL_MAC_TEST': '1'},
            })
            assert started['state'] == 'running'
            cursor = 0
            messages = []
            deadline = time.time() + 3
            while time.time() < deadline:
                snapshot = client.inspect('native-process', after=cursor)
                messages.extend(item['message'] for item in snapshot['logs'])
                cursor = snapshot['next_cursor']
                if snapshot['state'] != 'running':
                    break
                time.sleep(0.05)
            assert snapshot['state'] == 'succeeded', snapshot
            assert snapshot['exit_code'] == 0
            assert any('session_id=native-session' in line for line in messages)
            assert any('native worker ok' in line for line in messages)

            stdin_started = client.start({
                'id': 'native-stdin',
                'title': 'native stdin',
                'prompt': 'prompt over stdin',
                'command': 'read line; printf "stdin=%s\\n" "$line"',
                'workspace': str(workspace),
            })
            assert stdin_started['id'] == 'native-stdin'
            deadline = time.time() + 3
            while time.time() < deadline:
                stdin_snapshot = client.inspect('native-stdin')
                if stdin_snapshot['state'] != 'running':
                    break
                time.sleep(0.05)
            assert stdin_snapshot['state'] == 'succeeded', stdin_snapshot
            assert any(item['message'] == 'stdin=prompt over stdin' for item in stdin_snapshot['logs'])

            client.start({
                'id': 'native-stop',
                'title': 'native stop',
                'prompt': '',
                'command': 'sleep 10',
                'workspace': str(workspace),
            })
            client.stop('native-stop')
            deadline = time.time() + 3
            while time.time() < deadline:
                stop_snapshot = client.inspect('native-stop')
                if stop_snapshot['state'] != 'running':
                    break
                time.sleep(0.05)
            assert stop_snapshot['state'] == 'canceled', stop_snapshot
        finally:
            worker.shutdown()
            worker.server_close()
            socket_path.unlink(missing_ok=True)


def test_detectors() -> None:
    assert detect_http_status('plain number 429 is an id') is None
    assert detect_http_status('HTTP 429 retry-after: 12') == 429
    assert detect_http_status('HTTP/2 429 retry-after: 12') == 429
    assert detect_retry_after('HTTP 429 retry-after: 12') == 12
    assert detect_http_status('HTTP 401') == 401
    assert detect_http_status('status 503 upstream unavailable') == 503
    assert detect_http_status('unexpected status 401 Unauthorized: Missing bearer or basic authentication in header') == 401
    assert detect_recoverable_error('unexpected status 401 Unauthorized: Missing bearer or basic authentication in header') == (401, 'http_401')
    assert detect_http_status('request failed with 401: invalid_api_key') == 401
    assert detect_recoverable_error('No auth credentials found for upstream request') is not None
    assert detect_http_status('HTTP 408 request timeout') == 408
    assert detect_http_status('Too Many Requests') == 429
    assert detect_http_status('insufficient_quota from provider') == 429
    assert detect_http_status('Internal Server Error') == 500
    assert detect_http_status('Bad Gateway') == 502
    assert detect_http_status('Service Unavailable') == 503
    assert detect_http_status('Gateway Timeout from upstream') == 504
    assert detect_recoverable_error('connection reset by peer') == (None, 'connection_reset')
    assert detect_recoverable_error('Unable to locate device set: Error Domain=NSPOSIXErrorDomain Code=61 "Connection refused" CoreSimulatorService') is None
    assert detect_recoverable_error('xcrun: error: SDK "iphonesimulator" cannot be located') is None
    assert detect_recoverable_error('HTTP 502 Bad Gateway from model provider') == (502, 'http_502')
    assert detect_recoverable_error('APIConnectionError: socket hang up') is not None
    assert detect_recoverable_error('turn.failed while reconnecting stream') is not None
    assert detect_recoverable_error('ERROR codex_core::util: OutputTextDelta without active item') is not None
    assert detect_recoverable_error('The selected model is temporarily at capacity, please try again later') == (None, 'model_capacity_unavailable')
    assert detect_recoverable_error('No available model capacity for this deployment') == (None, 'model_capacity_unavailable')
    assert detect_recoverable_error('模型容量不足，当前暂时不可用') == (None, 'model_capacity_unavailable')
    assert detect_recoverable_error('session expired while resuming') == (None, 'session_unavailable')
    assert detect_recoverable_error('context window exceeded') == (None, 'session_unavailable')
    assert detect_stale_goal('如果要继续下一轮迭代，请新建一个目标或直接给我下一项任务。')
    assert detect_stale_goal('no active goal to resume')
    assert detect_stale_goal('当前没有可恢复的 active goal。上一轮只是按你的要求做勘察。')
    assert detect_stale_goal('当前没有活动 goal 可恢复。上一项只读审查已经完成。')
    assert detect_stale_goal('当前没有活动的 `/goal` 可恢复。上一轮只读侦察已经完成。')
    assert detect_stale_goal('这个 goal 已经是 `complete`，不能继续 resume。')
    assert detect_stale_goal('This goal is complete. Please create a new goal.')
    assert detect_stale_goal('Goal 已完成：用时约 8 分 53 秒，累计 tokens 206506。')
    assert detect_stale_goal('目标已完成。用量记录：`951382` tokens，耗时约 23 分 10 秒。')
    assert detect_stale_goal('目标已标记完成；记录用量：1,372,607 tokens，约 35 分 46 秒。')
    assert detect_stale_goal('或直接告诉我要继续处理哪一项，比如 P0 fallback。')
    assert detect_stale_goal('/goal resume\n`/goal 继续 v3 隋唐迁移下一轮迭代`')
    assert detect_goal_resume_required('The current goal is paused.')
    assert detect_goal_resume_required('goal status: blocked; use /goal resume')
    assert detect_goal_resume_required('目标已暂停，可以稍后继续。')
    assert not detect_goal_resume_required('network request was blocked by the firewall')
    assert detect_completion_signal('The goal is complete.')
    assert detect_completion_signal('Goal is already **complete**. Build still succeeds.')
    assert detect_completion_signal('Goal is already complete.') is True
    assert detect_completion_signal('任务已完成，可以继续输入新任务。') is True
    assert detect_completion_signal('working on the task') is False
    proc_net_dev = '''  Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
   lo: 1 0 0 0 0 0 0 0 2 0 0 0 0 0 0 0
 eth0: 123 0 0 0 0 0 0 0 456 0 0 0 0 0 0 0
'''
    assert parse_proc_net_dev(proc_net_dev) == (123, 456)
    proc_diskstats = '''   8       0 sda 10 0 20 0 30 0 40 0 0 0 0 0 0 0 0 0 0
   7       0 loop0 1 0 999 0 1 0 999 0 0 0 0 0 0 0 0 0 0
 259       0 nvme0n1 1 0 100 0 2 0 200 0 0 0 0 0 0 0 0 0 0
'''
    diskstats = parse_proc_diskstats(proc_diskstats)
    assert diskstats["read_bytes"] == (20 + 100) * 512
    assert diskstats["write_bytes"] == (40 + 200) * 512
    assert all(not item["name"].startswith("loop") for item in diskstats["devices"])


def test_latest_models_reasoning_fast_and_mac_modes() -> None:
    command = managed_codex_command(
        "codex exec --config 'model_reasoning_effort=\"high\"'",
        'gpt-5.6-luna',
        'low',
        True,
        model_capabilities={'supportedReasoningEfforts': [{'reasoningEffort': 'low'}], 'serviceTiers': ['fast']},
    )
    assert '--model gpt-5.6-luna' in command
    assert 'model_reasoning_effort="low"' in command
    assert 'model_reasoning_effort="high"' not in command
    assert 'service_tier="fast"' in command
    for model in ('gpt-5.6-luna', 'gpt-5.6-sol', 'gpt-5.6-terra'):
        assert model in managed_codex_command('codex exec', model, 'xhigh', False)

    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        from app import config as config_module
        from app.server import save_ui_settings
        old_settings_file = config_module.SETTINGS_FILE
        config_module.SETTINGS_FILE = Path(tmp) / 'settings.json'
        try:
            settings = Settings(mode='local-mac')
            normal = load_ui_settings(settings)
            assert normal['local_mac_execution_mode'] == 'normal'
            assert normal['recovery_beast_mode'] is False
            beast = save_ui_settings(settings, {'local_mac_execution_mode': 'beast', 'api_key_monitor_enabled': False})
            assert beast['recovery_beast_mode'] is True
            assert beast['throughput_beast_mode'] is True
            assert beast['api_key_monitor_enabled'] is False
        finally:
            config_module.SETTINGS_FILE = old_settings_file


def test_http_terminal_continue_uses_source_session() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        from app import config as config_module
        old_tasks_file = config_module.TASKS_FILE
        old_settings_file = config_module.SETTINGS_FILE
        config_module.TASKS_FILE = Path(tmp) / 'tasks.json'
        config_module.SETTINGS_FILE = Path(tmp) / 'settings.json'
        server = None
        try:
            server = create_server(Settings(mode='simulator', host='127.0.0.1', port=0, workspace_root=Path(tmp) / 'workspaces'))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f'http://127.0.0.1:{server.server_address[1]}'
            source = http_json(base, '/api/tasks', 'POST', {
                'title': 'terminal-source',
                'prompt': 'hi',
                'auto_continue_goal': False,
                'model': 'gpt-5.6-luna',
                'reasoning_effort': 'low',
                'fast_mode': True,
            })['task']
            deadline = time.time() + 4
            while time.time() < deadline:
                source = http_json(base, f"/api/tasks/{source['id']}")['task']
                if source['status'] == 'succeeded':
                    break
                time.sleep(0.05)
            assert source['status'] == 'succeeded'
            source['session_id'] = '0199a213-81c0-7800-8aa1-bbab2a035a53'
            server.control.store.patch_task(source['id'], session_id=source['session_id'])
            continued = http_json(base, f"/api/tasks/{source['id']}/continue", 'POST', {'prompt': 'next'})['task']
            assert continued['metadata']['continued_from_task_id'] == source['id']
            assert source['session_id'] in continued['metadata']['command']
            assert continued['metadata']['reasoning_effort'] == 'low'
            assert continued['metadata']['fast_mode'] is True
            deadline = time.time() + 4
            while time.time() < deadline:
                continued = http_json(base, f"/api/tasks/{continued['id']}")['task']
                if continued['status'] == 'succeeded':
                    break
                time.sleep(0.05)
            assert continued['status'] == 'succeeded'
            logs = http_json(base, f"/api/tasks/{continued['id']}/logs")['events']
            assert any(event['type'] == 'input' and event['message'] == 'next' for event in logs)
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
            config_module.TASKS_FILE = old_tasks_file
            config_module.SETTINGS_FILE = old_settings_file


def test_shared_session_policy_stall_applies_to_all_backends() -> None:
    policy = SessionHealthPolicy(300)
    assert policy.stalled({'last_progress_at': 700}, now=999) is None
    stalled = policy.stalled({'last_progress_at': 700}, now=1000)
    assert stalled is not None and stalled.code == 'session_stalled'
    assert detect_text_anomaly('ordinary successful output') is None
    assert incremental_log_lines(['a', 'b', 'c'], ['b', 'c', 'd']) == ['d']
    assert incremental_log_lines(['a', 'b'], ['x', 'model at capacity']) == ['x', 'model at capacity']

    for mode in ('local', 'local-mac', 'local-win', 'docker', 'kubectl'):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            settings = Settings(
                mode=mode,
                docker_mode_enabled=False,
                session_stall_timeout_seconds=300,
                session_health_interval_seconds=999,
                mac_worker_socket=Path(tmp) / 'missing-worker.sock',
            )
            store = TaskStore(Path(tmp) / 'tasks.json')
            manager = TaskManager(settings, store)
            task = store.create_task(
                f'{mode}-stalled',
                'hello',
                metadata={
                    'command': 'codex exec',
                    'auto_restart': True,
                    'runtime': {'last_progress_at': 700, 'started_at': 700},
                },
            )
            store.transition_task(task.id, 'running', message='seed running')
            recovered = manager._session_health_tick(now=1000)
            assert recovered == [task.id], (mode, recovered)
            waiting = store.get_task(task.id)
            assert waiting.status == 'waiting_recovery', (mode, waiting.to_dict())
            assert waiting.last_error_code == 'session_stalled'


def test_local_win_native_beast_recovery_chain() -> None:
    def win_python(code):
        return subprocess.list2cmdline([sys.executable, '-c', code])
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / 'workspace'
        workspace.mkdir()
        settings = Settings(
            mode='local-win',
            docker_mode_enabled=False,
            session_health_interval_seconds=999,
            session_stall_timeout_seconds=300,
        )
        store = TaskStore(root / 'tasks.json')
        manager = TaskManager(settings, store)
        win_settings = load_ui_settings(settings)
        assert win_settings['recovery_beast_mode'] is True
        assert win_settings['throughput_beast_mode'] is True
        assert win_settings['auto_recover_enabled'] is True

        managed = manager.create_task_record({'title': 'win-managed', 'prompt': 'hello', 'workspace': {'project_dir': str(workspace)}})
        assert '--yolo' in managed.metadata['command']
        assert '--sandbox' not in managed.metadata['command']
        assert "model_reasoning_effort" not in managed.metadata['command']
        assert "'model_reasoning_effort" not in managed.metadata['command']

        success = manager.create_and_start({
            'title': 'win-success',
            'prompt': 'hello',
            'managed': False,
            'command': win_python("print('session_id=win-session\\nwin ok')"),
            'workspace': {'project_dir': str(workspace)},
        })
        success = wait_for(store, success.id, {'succeeded', 'failed'}, timeout=3)
        assert success.status == 'succeeded', success.to_dict()
        assert success.session_id == 'win-session'
        assert success.metadata['runtime']['backend'] == 'local-win'

        capacity = manager.create_and_start({
            'title': 'win-capacity',
            'prompt': 'hello',
            'managed': False,
            'command': win_python("import time; print('model is temporarily at capacity', flush=True); time.sleep(2)"),
            'workspace': {'project_dir': str(workspace)},
        })
        capacity = wait_for(store, capacity.id, {'waiting_recovery', 'failed'}, timeout=3)
        assert capacity.status == 'waiting_recovery', capacity.to_dict()
        assert capacity.last_error_code == 'model_capacity_unavailable'

        marker = root / 'win-first-run'
        retry = manager.create_and_start({
            'title': 'win-retry',
            'prompt': 'hello',
            'managed': False,
            'command': win_python(f"import sys; from pathlib import Path; p=Path({str(marker)!r}); exists=p.exists(); p.touch(); print('session_id=win-recovered') if exists else sys.exit(9)"),
            'workspace': {'project_dir': str(workspace)},
            'recover_delay_seconds': 0,
        })
        retry = wait_for(store, retry.id, {'waiting_recovery', 'failed'}, timeout=3)
        assert retry.status == 'waiting_recovery', retry.to_dict()
        assert retry.last_error_code == 'native_exit_9'
        store.patch_task(retry.id, metadata={'runtime': {'next_retry_at': 0}})
        assert manager.recover_waiting_tasks()
        retry = wait_for(store, retry.id, {'succeeded', 'failed'}, timeout=3)
        assert retry.status == 'succeeded', retry.to_dict()
        assert retry.session_id == 'win-recovered'
        assert retry.metadata['runtime']['restart_count'] == 1
        assert retry.metadata['runtime']['resume_mode'] is True

        stalled = manager.create_and_start({
            'title': 'win-stalled-process',
            'prompt': 'hello',
            'managed': False,
            'command': win_python('import time; time.sleep(10)'),
            'workspace': {'project_dir': str(workspace)},
        })
        store.patch_task(stalled.id, metadata={'runtime': {'last_progress_at': 1}})
        assert manager._session_health_tick(now=302) == [stalled.id]
        stalled = store.get_task(stalled.id)
        assert stalled.status == 'waiting_recovery'
        assert stalled.last_error_code == 'session_stalled'

        from app import config as config_module
        old_tasks_file = config_module.TASKS_FILE
        old_settings_file = config_module.SETTINGS_FILE
        config_module.TASKS_FILE = root / 'win-api-tasks.json'
        config_module.SETTINGS_FILE = root / 'win-api-settings.json'
        api_workspace = root / 'api-workspaces'
        api_workspace.mkdir()
        api_server = None
        try:
            api_settings = Settings(
                mode='local-win',
                host='127.0.0.1',
                port=0,
                workspace_root=api_workspace,
                docker_mode_enabled=False,
                session_health_interval_seconds=999,
            )
            api_server = create_server(api_settings)
            threading.Thread(target=api_server.serve_forever, daemon=True).start()
            base = f'http://127.0.0.1:{api_server.server_address[1]}'
            cfg = http_json(base, '/api/config')
            assert cfg['mode'] == 'local-win'
            assert cfg['ui_settings']['recovery_beast_mode'] is True
            assert cfg['ui_settings']['throughput_beast_mode'] is True
            assert cfg['session_stall_timeout_seconds'] == 300
            api_task = http_json(base, '/api/tasks', 'POST', {
                'title': 'webui-win-task',
                'prompt': 'hello',
                'managed': False,
                'command': win_python("print('session_id=webui-win')"),
            })['task']
            deadline = time.time() + 3
            while time.time() < deadline:
                api_task = http_json(base, f"/api/tasks/{api_task['id']}")['task']
                if api_task['status'] in {'succeeded', 'failed'}:
                    break
                time.sleep(0.05)
            assert api_task['status'] == 'succeeded', api_task
            assert api_task['session_id'] == 'webui-win'
        finally:
            if api_server is not None:
                api_server.shutdown()
                api_server.server_close()
            config_module.TASKS_FILE = old_tasks_file
            config_module.SETTINGS_FILE = old_settings_file


def test_recovery_command_keeps_supported_exec_flags() -> None:
    command = "codex exec --sandbox danger-full-access --skip-git-repo-check --model gpt-5.5 --config 'model_reasoning_effort=\"high\"'"
    recovered = recovery_command(command, 'fixture/session:resume')
    assert recovered.startswith('codex exec resume ')
    assert '--yolo' in recovered
    assert '--sandbox' not in recovered
    assert '--skip-git-repo-check' in recovered
    assert '--model gpt-5.5' in recovered
    assert 'model_reasoning_effort=' not in recovered
    assert recovered.endswith(' fixture/session:resume -')
    assert '--last' not in recovered


def test_watchdog_detects_stale_subagent_goal_signal() -> None:
    from scripts import recovery_watchdog
    from scripts.recovery_watchdog import QUIET_RESUME_TIMEOUT_SECONDS, quiet_resume_restart_count, is_exhausted_quiet_resume_task, is_quiet_resume_task, is_stale_goal_task

    task = {
        'metadata': {
            'runtime': {
                'last_cli_output': 'ERROR codex_core::tools::router: error=agent with id 019f3903-d11b-75e0-8ed9-05751a250eac not found',
            },
        },
    }
    assert is_stale_goal_task(task) is True
    assert is_quiet_resume_task({
        'metadata': {'runtime': {'last_cli_output': '/goal resume', 'restart_count': 1, 'last_cli_output_at': 1000}},
    }, now=1000 + QUIET_RESUME_TIMEOUT_SECONDS + 1) is True
    assert is_quiet_resume_task({
        'metadata': {'runtime': {'last_cli_output': 'warning: Heads up: Long threads and multiple compactions can cause the model to be less accurate.', 'restart_count': 1, 'last_cli_output_at': 1000}},
    }, now=1000 + QUIET_RESUME_TIMEOUT_SECONDS + 1) is True
    assert is_quiet_resume_task({
        'metadata': {'runtime': {'last_cli_output': '/goal resume', 'restart_count': 1, 'last_cli_output_at': 1000}},
    }, now=1000 + QUIET_RESUME_TIMEOUT_SECONDS - 1) is False
    assert is_quiet_resume_task({
        'metadata': {'runtime': {'last_cli_output': 'real output', 'restart_count': 1, 'last_cli_output_at': 1000}},
    }, now=1000 + QUIET_RESUME_TIMEOUT_SECONDS + 1) is False
    assert quiet_resume_restart_count({
        'metadata': {'runtime': {'last_cli_output': '/goal resume', 'restart_count': 3, 'last_cli_output_at': 1000}},
    }) == 3
    assert is_exhausted_quiet_resume_task({
        'metadata': {'runtime': {'last_cli_output': '/goal resume', 'restart_count': 3}},
    }) is True
    assert is_exhausted_quiet_resume_task({
        'metadata': {'runtime': {'last_cli_output': '/goal resume', 'restart_count': 2}},
    }) is False
    recovery_watchdog.API_FAILURES = 0
    assert recovery_watchdog.record_api_probe(False) == 1
    assert recovery_watchdog.record_api_probe(False) == 2
    assert recovery_watchdog.record_api_probe(True) == 0
    tasks = [
        {'title': '项目1-alpha-running', 'status': 'running', 'metadata': {'runtime': {}}},
        {'title': '项目2-beta-waiting', 'status': 'waiting_recovery', 'metadata': {'runtime': {}}},
        {'title': '项目3-gamma-succeeded', 'status': 'succeeded', 'metadata': {'runtime': {}}},
    ]
    assert recovery_watchdog.continuous_create_budget(tasks, {'cwnd': 4, 'max_window': 4}) == 2
    assert recovery_watchdog.continuous_create_budget(tasks, {'cwnd': 1, 'max_window': 4}) == 0


def test_local_recoverable_restart_succeeds() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        marker = Path(tmp) / 'first-run'
        workspace = Path(tmp) / 'workspace'
        workspace.mkdir()
        command = f"if [ ! -f {marker} ]; then touch {marker}; printf 'HTTP 503 retry-after: 1\\n'; exit 1; else printf 'session_id=recovered\\nhi ok\\n'; fi"
        settings = Settings(mode='local', docker_mode_enabled=False)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        task = manager.create_and_start({
            'title': 'local-retry',
            'prompt': 'hi',
            'command': command,
            'workspace': {'project_dir': str(workspace), 'mount_path': '/workspace'},
            'recover_delay_seconds': 1,
        })
        waiting = wait_for(store, task.id, {'waiting_recovery', 'failed'}, timeout=5)
        assert waiting.status == 'waiting_recovery', waiting.to_dict()
        store.patch_task(task.id, metadata={'runtime': {'next_retry_at': 0}})
        restarted = manager.recover_waiting_tasks()
        assert restarted
        done = wait_for(store, task.id, {'succeeded', 'failed'}, timeout=5)
        assert done.status == 'succeeded', done.to_dict()
        assert done.session_id == 'recovered'
        assert done.metadata['runtime']['restart_count'] == 1
        assert done.last_http_status is None
        assert done.last_error_code is None
        assert done.last_error_message is None


def test_local_goal_success_waits_for_resume() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        workspace = Path(tmp) / 'workspace'
        workspace.mkdir()
        command = "printf 'session_id=local-goal\\nfinished small turn\\n'; exit 0"
        settings = Settings(mode='local', docker_mode_enabled=False)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        task = manager.create_and_start({
            'title': 'local-goal',
            'prompt': '/goal keep improving',
            'command': command,
            'workspace': {'project_dir': str(workspace), 'mount_path': '/workspace'},
            'resume_command': '/goal resume',
        })
        detail = wait_for(store, task.id, {'waiting_recovery', 'succeeded', 'failed'}, timeout=5)
        assert detail.status == 'waiting_recovery', detail.to_dict()
        assert detail.session_id == 'local-goal'
        assert detail.metadata['runtime']['continuation_count'] == 1
        assert detail.metadata['runtime']['exit_code'] == 0


def test_local_goal_explicit_completion_is_succeeded() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='local', docker_mode_enabled=False, session_health_interval_seconds=999)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        task = manager.create_and_start({
            'title': 'completed-goal',
            'prompt': '/goal finish this work',
            'managed': False,
            'command': "printf 'session_id=completed-goal-session\\nThe goal is complete.\\n'",
            'workspace': {'project_dir': tmp},
        })
        task = wait_for(store, task.id, {'succeeded', 'waiting_recovery', 'failed'}, timeout=3)
        assert task.status == 'succeeded', task.to_dict()
        assert task.metadata['runtime']['completion_detected'] is True


def test_imported_goal_blocked_resumes_with_goal_command() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        root = Path(tmp)
        marker = root / 'attempted'
        captured = root / 'stdin.txt'
        command = (
            f'read line; if [ ! -f "{marker}" ]; then touch "{marker}"; '
            f'printf "goal is blocked\\n"; exit 1; else printf "%s" "$line" > "{captured}"; '
            'printf "The goal is complete.\\n"; fi'
        )
        settings = Settings(mode='local', docker_mode_enabled=False, session_health_interval_seconds=999)
        store = TaskStore(root / 'tasks.json')
        manager = TaskManager(settings, store)
        task = manager.create_and_start({
            'title': 'imported-blocked-goal',
            'prompt': '/resume',
            'managed': False,
            'command': command,
            'workspace': {'project_dir': tmp},
            'imported_local_task': True,
            'resume_command': '/resume',
            'recover_delay_seconds': 0,
        })
        waiting = wait_for(store, task.id, {'waiting_recovery', 'failed'}, timeout=3)
        assert waiting.status == 'waiting_recovery', waiting.to_dict()
        assert waiting.metadata['resume_command'] == '/goal resume'
        assert waiting.last_error_code == 'goal_resume_required'
        assert manager.recover_waiting_tasks(ignore_delay=True)
        done = wait_for(store, task.id, {'succeeded', 'failed'}, timeout=3)
        assert done.status == 'succeeded', done.to_dict()
        assert captured.read_text(encoding='utf-8') == '/goal resume'


def test_simulator_goal_success_waits_for_resume() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='simulator')
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        task = manager.create_and_start({
            'title': 'sim-goal',
            'prompt': '/goal keep improving',
            'command': settings.default_command,
            'resume_command': '/goal resume',
        })
        detail = wait_for(store, task.id, {'waiting_recovery', 'succeeded', 'failed'}, timeout=5)
        assert detail.status == 'waiting_recovery', detail.to_dict()
        assert detail.metadata['runtime']['continuation_count'] == 1
        assert detail.metadata['runtime']['exit_code'] == 0


def test_recovery_batch_limit_and_window_math() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='simulator')
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        task_ids = []
        for index in range(3):
            task = store.create_task(
                f'waiting-{index}',
                'hello',
                namespace=settings.namespace,
                metadata={
                    'command': settings.default_command,
                    'auto_restart': True,
                    'runtime': {'next_retry_at': 0, 'restart_count': 0},
                },
            )
            store.transition_task(task.id, 'running', message='seed running')
            store.transition_task(task.id, 'waiting_recovery', message='seed waiting')
            task_ids.append(task.id)
        restarted = manager.recover_waiting_tasks(batch_limit=2)
        assert len(restarted) == 2
        time.sleep(0.1)
        restart_counts = [store.get_task(task_id).metadata['runtime'].get('restart_count', 0) for task_id in task_ids]
        assert sorted(restart_counts) == [0, 1, 1], restart_counts
        for task_id, count in zip(task_ids, restart_counts):
            if count:
                wait_for(store, task_id, {'succeeded', 'failed', 'waiting_recovery'}, timeout=3)

        cleared = manager.recover_waiting_tasks(batch_limit=10)
        for task in cleared:
            wait_for(store, task.id, {'succeeded', 'failed', 'waiting_recovery'}, timeout=3)
        delayed = store.create_task(
            'delayed-waiting',
            'hello',
            namespace=settings.namespace,
            metadata={
                'command': settings.default_command,
                'auto_restart': True,
                'runtime': {'next_retry_at': time.time() + 3600, 'restart_count': 0},
            },
        )
        store.transition_task(delayed.id, 'running', message='seed running')
        store.transition_task(delayed.id, 'waiting_recovery', message='seed delayed waiting')
        assert manager.recover_waiting_tasks(batch_limit=1) == []
        restarted_delayed = manager.recover_waiting_tasks(batch_limit=1, ignore_delay=True)
        assert len(restarted_delayed) == 1
        assert restarted_delayed[0].id == delayed.id
        wait_for(store, delayed.id, {'succeeded', 'failed', 'waiting_recovery'}, timeout=3)

        control = ControlPlane.__new__(ControlPlane)
        control.ui_settings = {'recovery_max_window': 8, 'recovery_backoff_seconds': 1}
        control.recovery_scheduler = {
            'cwnd': 1.0,
            'ssthresh': 4.0,
            'max_window': 8,
            'last_error_seen_at': 0.0,
            'pending_confirmation': True,
        }
        control._recovery_increase(time.time())
        assert control.recovery_scheduler['cwnd'] == 2.0
        control._recovery_backoff('test', time.time())
        assert control.recovery_scheduler['cwnd'] == 1.0
        assert control.recovery_scheduler['state'] == 'backoff'
        control.ui_settings['recovery_backoff_seconds'] = 0
        control._recovery_backoff('zero', time.time())
        assert control.recovery_scheduler['pause_until'] <= time.time() + 0.5

        failed_batch = store.create_task(
            'failed-batch',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'runtime': {'last_recoverable_at': time.time()}},
        )
        store.transition_task(failed_batch.id, 'running', message='seed running')
        store.transition_task(failed_batch.id, 'waiting_recovery', message='seed recoverable')
        control.store = store
        control.recovery_scheduler.update(
            {
                'last_batch_at': time.time() - 1,
                'last_batch_task_ids': [failed_batch.id],
            }
        )
        confirmed, reason = control._recovery_batch_confirmed()
        assert confirmed is False
        assert reason == 'batch_recoverable_error'
        failed, reason = control._recovery_batch_failed()
        assert failed is True
        assert reason == 'batch_recoverable_error'

        failed_429 = store.create_task(
            'failed-429-batch',
            'hello',
            namespace=settings.namespace,
            metadata={
                'command': settings.default_command,
                'runtime': {
                    'last_recoverable_at': time.time(),
                    'last_recoverable_http_status': 429,
                    'last_recoverable_error_code': '429',
                },
            },
        )
        store.transition_task(failed_429.id, 'running', message='seed running')
        store.transition_task(failed_429.id, 'waiting_recovery', message='seed 429')
        control.recovery_scheduler.update(
            {
                'cwnd': 8.0,
                'last_batch_at': time.time() - 1,
                'last_batch_task_ids': [failed_429.id],
            }
        )
        failed, reason = control._recovery_batch_failed()
        assert failed is True
        assert reason == 'batch_recoverable_error_http_429'
        control._recovery_backoff(reason, time.time())
        assert control.recovery_scheduler['cwnd'] == 1.0
        assert control.recovery_scheduler['last_congestion_at'] > 0

        stale_canceled = store.create_task(
            'stale-canceled',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'runtime': {'cancel_reason': 'stale_goal'}},
        )
        store.transition_task(stale_canceled.id, 'running', message='seed running')
        store.transition_task(stale_canceled.id, 'canceled', message='stale replaced')
        control.recovery_scheduler.update(
            {
                'last_batch_at': time.time() - 1,
                'last_batch_task_ids': [stale_canceled.id],
            }
        )
        failed, reason = control._recovery_batch_failed()
        assert failed is False
        confirmed, reason = control._recovery_batch_confirmed()
        assert confirmed is True
        control.recovery_scheduler.update(
            {
                'last_batch_at': time.time(),
                'last_batch_task_ids': [stale_canceled.id],
            }
        )
        assert control._recovery_batch_resolved_without_wait() is True

        goal_turn = store.create_task(
            'goal-turn',
            '/goal keep improving',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'runtime': {'last_goal_turn_completed_at': time.time()}},
        )
        store.transition_task(goal_turn.id, 'running', message='seed running')
        store.transition_task(goal_turn.id, 'waiting_recovery', message='goal turn completed')
        control.recovery_scheduler.update(
            {
                'last_batch_at': time.time() - 1,
                'last_batch_task_ids': [goal_turn.id],
            }
        )
        failed, reason = control._recovery_batch_failed()
        assert failed is False
        confirmed, reason = control._recovery_batch_confirmed()
        assert confirmed is True
        control.recovery_scheduler.update(
            {
                'last_batch_at': time.time() - 1,
                'last_batch_task_ids': [goal_turn.id],
            }
        )
        assert control._recovery_batch_resolved_without_wait() is True

        quiet_resume = store.create_task(
            'quiet-resume',
            '/goal keep improving',
            namespace=settings.namespace,
            metadata={
                'command': settings.default_command,
                'runtime': {
                    'last_cli_output': '/goal resume',
                    'restart_count': 1,
                    'last_cli_output_at': time.time() - 30,
                    'last_heartbeat': time.time(),
                    'pod_phase': 'Running',
                },
            },
        )
        store.transition_task(quiet_resume.id, 'running', message='quiet resume')
        control.ui_settings['recovery_confirm_seconds'] = 20
        control.recovery_scheduler.update(
            {
                'last_batch_at': time.time() - 30,
                'last_batch_task_ids': [quiet_resume.id],
            }
        )
        failed, reason = control._recovery_batch_failed()
        assert failed is True
        assert reason == 'batch_quiet_resume'
        confirmed, reason = control._recovery_batch_confirmed()
        assert confirmed is False
        assert reason == 'batch_quiet_resume'

        quiet_resume_warning = store.create_task(
            'quiet-resume-warning',
            '/goal keep improving',
            namespace=settings.namespace,
            metadata={
                'command': settings.default_command,
                'runtime': {
                    'last_cli_output': 'warning: Heads up: Long threads and multiple compactions can cause the model to be less accurate.',
                    'restart_count': 1,
                    'last_cli_output_at': time.time() - 30,
                    'last_heartbeat': time.time(),
                    'pod_phase': 'Running',
                },
            },
        )
        store.transition_task(quiet_resume_warning.id, 'running', message='quiet resume warning')
        control.recovery_scheduler.update(
            {
                'last_batch_at': time.time() - 30,
                'last_batch_task_ids': [quiet_resume_warning.id],
            }
        )
        failed, reason = control._recovery_batch_failed()
        assert failed is True
        assert reason == 'batch_quiet_resume'

        running_task = store.create_task(
            '项目99-running',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {}},
        )
        store.transition_task(running_task.id, 'running', message='already running')
        extra_running_ids = []
        for index in range(2):
            extra = store.create_task(
                f'项目98-running-{index}',
                'hello',
                namespace=settings.namespace,
                metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {}},
            )
            store.transition_task(extra.id, 'running', message='already running')
            extra_running_ids.append(extra.id)
        control.recovery_scheduler.update(
            {
                'cwnd': 1.0,
                'max_window': 8,
                'pending_confirmation': False,
                'last_batch_task_ids': [],
            }
        )
        recovered = control._recover_one_window(time.time())
        assert recovered == []
        assert control.recovery_scheduler['pending_confirmation'] is True
        assert control.recovery_scheduler['cwnd'] == 1.0
        assert set(control.recovery_scheduler['last_batch_task_ids']) == {running_task.id, *extra_running_ids, quiet_resume.id, quiet_resume_warning.id}


def test_recovery_window_deduplicates_projects() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='simulator')
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        control = ControlPlane.__new__(ControlPlane)
        control.settings = settings
        control.store = store
        control.manager = manager
        control.ui_settings = {'recovery_max_window': 3, 'recovery_beast_mode': True}
        control.recovery_scheduler = {
            'cwnd': 3.0,
            'ssthresh': 4.0,
            'max_window': 3,
            'pending_confirmation': False,
            'last_batch_task_ids': [],
            'started_total': 0,
            'last_probe_ok': True,
        }
        running = store.create_task(
            '项目50-running',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {}},
        )
        store.transition_task(running.id, 'running', message='already running')
        target = store.create_task(
            '项目51-waiting',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {'next_retry_at': time.time() + 3600}},
        )
        store.transition_task(target.id, 'running', message='seed running')
        store.transition_task(target.id, 'waiting_recovery', message='seed waiting')
        duplicate = store.create_task(
            '项目50-duplicate-waiting',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {'next_retry_at': 0}},
        )
        store.transition_task(duplicate.id, 'running', message='seed running')
        store.transition_task(duplicate.id, 'waiting_recovery', message='seed duplicate waiting')
        generic = store.create_task(
            'generic-waiting',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {'next_retry_at': 0}},
        )
        store.transition_task(generic.id, 'running', message='seed running')
        store.transition_task(generic.id, 'waiting_recovery', message='seed generic waiting')

        recovered = control._recover_one_window(time.time())
        assert {task.id for task in recovered} == {target.id, generic.id}
        assert store.get_task(duplicate.id).status == 'waiting_recovery'
        wait_for(store, target.id, {'succeeded', 'failed', 'waiting_recovery'}, timeout=3)
        wait_for(store, generic.id, {'succeeded', 'failed', 'waiting_recovery'}, timeout=3)


def test_kubectl_watcher_updates_traffic() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='kubectl', poll_interval_seconds=0.05)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        fake = FakeKubectl()
        manager._kubectl = fake
        task = store.create_task('k8s-task', 'hello', namespace=settings.namespace, metadata={'command': settings.default_command, 'runtime': {}})
        store.patch_task(task.id, session_id='k8s-session', pod_name='fake-pod')
        store.transition_task(task.id, 'running', message='test running')
        manager._new_stop(task.id)
        thread = threading.Thread(target=manager._watch_kubectl, args=(task.id,), daemon=True)
        thread.start()
        time.sleep(0.15)
        manager._stops[task.id].set()
        thread.join(timeout=1)
        detail = store.get_task(task.id)
        assert fake.traffic_called
        assert detail.metadata['runtime']['traffic_rx_bytes'] == 111
        assert detail.metadata['runtime']['traffic_tx_bytes'] == 222
        assert detail.status == 'waiting_recovery'
        assert detail.last_http_status == 503
        assert detail.retry_after_seconds == 7
        assert detail.session_id == 'fake-session'
        assert fake.deleted


def test_kubectl_missing_pod_waits_for_recovery() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='kubectl', poll_interval_seconds=0.05)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        manager._kubectl = FakeMissingKubectl()
        task = store.create_task(
            'missing-task',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {}},
        )
        store.patch_task(task.id, session_id='k8s-session', pod_name='missing-pod')
        store.transition_task(task.id, 'running', message='test running')
        manager._new_stop(task.id)
        thread = threading.Thread(target=manager._watch_kubectl, args=(task.id,), daemon=True)
        thread.start()
        detail = wait_for(store, task.id, {'waiting_recovery', 'failed'}, timeout=2)
        manager._stops[task.id].set()
        thread.join(timeout=1)
        assert detail.status == 'waiting_recovery', detail.to_dict()
        assert detail.last_error_code == 'pod_missing'
        assert detail.metadata['runtime']['pod_phase'] == 'Missing'


def test_kubectl_interrupted_exit_waits_for_recovery() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='kubectl', poll_interval_seconds=0.05)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        fake = FakeTerminatedKubectl()
        manager._kubectl = fake
        task = store.create_task(
            'interrupted-task',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {}},
        )
        store.patch_task(task.id, session_id='k8s-session', pod_name='interrupted-pod')
        store.transition_task(task.id, 'running', message='test running')
        manager._new_stop(task.id)
        thread = threading.Thread(target=manager._watch_kubectl, args=(task.id,), daemon=True)
        thread.start()
        detail = wait_for(store, task.id, {'waiting_recovery', 'failed'}, timeout=2)
        manager._stops[task.id].set()
        thread.join(timeout=1)
        assert detail.status == 'waiting_recovery', detail.to_dict()
        assert detail.last_error_code == 'reconnecting', detail.to_dict()
        assert fake.deleted




def test_kubectl_goal_success_waits_for_resume() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='kubectl', poll_interval_seconds=0.05)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        fake = FakeSucceededGoalKubectl()
        manager._kubectl = fake
        task = store.create_task(
            'goal-task',
            '/goal keep improving',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'resume_command': '/goal resume', 'runtime': {}},
        )
        store.patch_task(task.id, session_id='goal-session', pod_name='goal-pod')
        store.transition_task(task.id, 'running', message='test running')
        manager._new_stop(task.id)
        thread = threading.Thread(target=manager._watch_kubectl, args=(task.id,), daemon=True)
        thread.start()
        detail = wait_for(store, task.id, {'waiting_recovery', 'succeeded', 'failed'}, timeout=2)
        manager._stops[task.id].set()
        thread.join(timeout=1)
        assert detail.status == 'waiting_recovery', detail.to_dict()
        assert detail.last_error_code is None, detail.to_dict()
        assert detail.metadata['runtime']['continuation_count'] == 1
        assert fake.deleted


def test_kubectl_stale_goal_success_is_canceled_for_fresh_task() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='kubectl', poll_interval_seconds=0.05)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        fake = FakeSucceededStaleGoalKubectl()
        manager._kubectl = fake
        task = store.create_task(
            'goal-task',
            '/goal keep improving',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'resume_command': '/goal resume', 'runtime': {}},
        )
        store.patch_task(task.id, session_id='goal-session', pod_name='goal-pod')
        store.transition_task(task.id, 'running', message='test running')
        manager._new_stop(task.id)
        thread = threading.Thread(target=manager._watch_kubectl, args=(task.id,), daemon=True)
        thread.start()
        detail = wait_for(store, task.id, {'waiting_recovery', 'succeeded', 'failed', 'canceled'}, timeout=2)
        manager._stops[task.id].set()
        thread.join(timeout=1)
        assert detail.status == 'canceled', detail.to_dict()
        assert detail.last_error_code == 'stale_goal', detail.to_dict()
        assert detail.metadata['runtime']['cancel_reason'] == 'stale_goal'
        assert fake.deleted


def test_kubectl_running_stale_goal_is_canceled_for_fresh_task() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='kubectl', poll_interval_seconds=0.05)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        fake = FakeRunningStaleGoalKubectl()
        manager._kubectl = fake
        task = store.create_task(
            'goal-task',
            '/goal keep improving',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'resume_command': '/goal resume', 'runtime': {}},
        )
        store.patch_task(task.id, session_id='goal-session', pod_name='goal-pod')
        store.transition_task(task.id, 'running', message='test running')
        manager._new_stop(task.id)
        thread = threading.Thread(target=manager._watch_kubectl, args=(task.id,), daemon=True)
        thread.start()
        detail = wait_for(store, task.id, {'waiting_recovery', 'succeeded', 'failed', 'canceled'}, timeout=2)
        manager._stops[task.id].set()
        thread.join(timeout=1)
        assert detail.status == 'succeeded', detail.to_dict()
        assert detail.last_error_code is None, detail.to_dict()
        assert detail.metadata['runtime']['completion_detected'] is True
        assert fake.deleted


def test_kubectl_start_recoverable_error_waits_for_recovery() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='kubectl', poll_interval_seconds=0.05)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        manager._kubectl = FakeStartRecoverableKubectl()
        task = store.create_task(
            'start-recoverable',
            'hello',
            namespace=settings.namespace,
            metadata={'command': settings.default_command, 'auto_restart': True, 'runtime': {}},
        )
        detail = manager.start_task(task.id)
        assert detail.status == 'waiting_recovery', detail.to_dict()
        assert detail.last_http_status == 429, detail.to_dict()
        assert detail.metadata['runtime']['waiting_recovery'] is True
        assert detail.metadata['runtime']['last_recoverable_http_status'] == 429


def test_pending_unschedulable_triggers_node_command() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        marker = Path(tmp) / 'node-provisioned.txt'
        settings = Settings(mode='kubectl', poll_interval_seconds=0.05)
        store = TaskStore(Path(tmp) / 'tasks.json')
        manager = TaskManager(settings, store)
        manager._kubectl = FakePendingKubectl()
        task = store.create_task(
            'pending-task',
            'hello',
            namespace=settings.namespace,
            metadata={
                'command': settings.default_command,
                'runtime': {},
                'node': {'provision_mode': 'command', 'provision_command': f'printf provisioned > {marker}'},
            },
        )
        store.patch_task(task.id, session_id='k8s-session', pod_name='pending-pod')
        store.transition_task(task.id, 'running', message='test pending')
        manager._new_stop(task.id)
        thread = threading.Thread(target=manager._watch_kubectl, args=(task.id,), daemon=True)
        thread.start()
        deadline = time.time() + 2
        while time.time() < deadline and not marker.exists():
            time.sleep(0.05)
        manager._stops[task.id].set()
        thread.join(timeout=1)
        detail = store.get_task(task.id)
        assert marker.read_text() == 'provisioned'
        assert 'unschedulable' in detail.metadata['node_runtime']['triggers']


def test_metrics_summary() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='simulator')
        settings.data_dir
        control = ControlPlane(settings)
        control.store = TaskStore(Path(tmp) / 'tasks.json')
        control.manager = TaskManager(settings, control.store)
        task = control.manager.create_and_start({'title': 'metrics', 'prompt': 'hello', 'command': settings.default_command})
        detail = wait_for(control.store, task.id, {'succeeded', 'failed'})
        metrics = collect_metrics(control)
        assert metrics['total_tasks'] == 1
        assert metrics['status_counts'][detail.status] == 1
        assert metrics['traffic_rx_bytes'] > 0
        assert 'task_speed' in metrics
        assert metrics['task_speed']['completed_sample_size'] >= 1
        assert metrics['task_speed']['avg_completed_duration_seconds'] >= 0


def http_json(base: str, path: str, method: str = 'GET', payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data, method=method, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=5) as response:
        return json.loads(response.read().decode())


def test_http_api_settings_logs_delete_and_stats() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        codex_dir = Path(tmp) / '.codex'
        codex_dir.mkdir()
        (codex_dir / 'config.toml').write_text('approval_policy = "never"\n', encoding='utf-8')
        settings = Settings(mode='simulator', host='127.0.0.1', port=0, workspace_root=Path(tmp) / 'codex')
        # Settings is slotted; patch module-level paths by replacing the properties' backing files through env is cumbersome,
        # so use isolated data files by constructing then assigning process env before server creation is avoided here.
        settings_file = Path(tmp) / 'settings.json'
        tasks_file = Path(tmp) / 'tasks.json'
        from app import config as config_module
        from app import server as server_module
        old_tasks_file = config_module.TASKS_FILE
        old_settings_file = config_module.SETTINGS_FILE
        old_probe = server_module.run_curl_api_probe
        config_module.TASKS_FILE = tasks_file
        config_module.SETTINGS_FILE = settings_file
        server_module.run_curl_api_probe = lambda codex_path, model: {
            'probe_method': 'curl',
            'provider': 'test',
            'base_url': 'http://127.0.0.1:1',
            'model_name': model,
            'curl_available': True,
            'http_status': 200,
            'duration_seconds': 0.01,
            'ok': True,
            'last_error': None,
        }
        try:
            server = create_server(settings)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_address[1]}'
            cfg = http_json(base, '/api/config')
            assert 'ui_settings' in cfg
            assert cfg['ui_settings']['statistics_enabled'] is True
            assert cfg['ui_settings']['audit_enabled'] is True
            disabled_settings = http_json(base, '/api/settings', 'POST', {'statistics_enabled': False, 'audit_enabled': False})['settings']
            assert disabled_settings['statistics_enabled'] is False
            disabled_stats = http_json(base, '/api/stats?window=1m')
            assert disabled_stats['enabled'] is False and disabled_stats['series'] == []
            saved = http_json(base, '/api/settings', 'POST', {'statistics_enabled': True, 'audit_enabled': True, 'recovery_beast_mode': True, 'default_command': 'codex --disable plugin_sharing'})
            assert saved['settings']['statistics_enabled'] is True
            assert saved['settings']['recovery_beast_mode'] is True
            imported = http_json(base, '/api/settings/import-codex', 'POST', {'source_path': str(codex_dir), 'mount_path': '/root/.codex'})
            assert imported['settings']['use_external_codex_config'] is True
            auth = http_json(base, '/api/auth-status')
            assert auth['auth']['configured'] is True
            probe = http_json(base, '/api/auth-probe', 'POST', {'model': '5.4mini'})
            assert probe['auth']['probe_method'] == 'curl'
            assert probe['auth']['http_status'] == 200
            created = http_json(base, '/api/tasks', 'POST', {'title': 'http-task', 'prompt': 'hello'})['task']
            detail = wait_for(server.RequestHandlerClass.__closure__[0].cell_contents.store, created['id'], {'succeeded', 'failed'}) if False else None
            deadline = time.time() + 5
            while time.time() < deadline:
                detail = http_json(base, f"/api/tasks/{created['id']}")['task']
                if detail['status'] in {'succeeded', 'failed'}:
                    break
                time.sleep(0.1)
            logs = http_json(base, f"/api/tasks/{created['id']}/logs")
            assert logs['events']
            audit = http_json(base, f"/api/tasks/{created['id']}/audit")
            assert audit['enabled'] is True
            assert any(item['action'] == 'task.create_start' for item in audit['platform_records'])
            http_json(base, '/api/settings', 'POST', {'statistics_enabled': True, 'audit_enabled': False, 'default_command': 'codex --disable plugin_sharing'})
            disabled_audit = http_json(base, f"/api/tasks/{created['id']}/audit")
            assert disabled_audit['enabled'] is False and disabled_audit['packets'] == []
            assert any(item['action'] == 'task.create_start' for item in disabled_audit['platform_records'])
            http_json(base, '/api/settings', 'POST', {'statistics_enabled': True, 'audit_enabled': True, 'default_command': 'codex --disable plugin_sharing'})
            stats = http_json(base, '/api/stats?window=1m')
            assert stats['enabled'] is True and stats['series']
            assert stats['data_quality'] in {'sampled', 'insufficient_history'}
            assert 'disk_io' in stats['summary']
            assert 'task_speed' in stats['summary']
            assert 'ssd_write_bytes' in stats['series'][-1]
            assert 'ssd_write_bytes_per_sec' in stats['series'][-1]
            assert 'task_completion_rate_per_min' in stats['series'][-1]
            assert 'avg_running_duration_seconds' in stats['series'][-1]
            manifest = http_json(base, f"/api/tasks/{created['id']}/manifest")['manifest']
            assert 'codex-config' in manifest and str(codex_dir) in manifest
            assert 'task-workspace' in manifest and '/workspace' in manifest
            assert (Path(tmp) / 'codex' / 'http-task').is_dir()
            workspaces = http_json(base, '/api/workspaces')
            assert any(item['name'] == 'http-task' for item in workspaces['dirs'])
            start_only = http_json(base, '/api/tasks', 'POST', {'title': 'start-only', 'prompt': 'hello', 'start_immediately': False})['task']
            http_json(base, f"/api/tasks/{start_only['id']}/start", 'POST', {'reason': 'smoke'})
            resume_only = http_json(base, '/api/tasks', 'POST', {'title': 'resume-only', 'prompt': 'hello', 'start_immediately': False})['task']
            http_json(base, f"/api/tasks/{resume_only['id']}/resume", 'POST', {'reason': 'smoke'})
            platform_audit = http_json(base, '/api/platform-audit?target_type=task')['records']
            assert any(item['action'] == 'task.start' and item['target_id'] == start_only['id'] for item in platform_audit)
            assert any(item['action'] == 'task.resume' and item['target_id'] == resume_only['id'] for item in platform_audit)
            start_audit = http_json(base, f"/api/tasks/{start_only['id']}/audit")
            resume_audit = http_json(base, f"/api/tasks/{resume_only['id']}/audit")
            assert any(item['action'] == 'task.start' for item in start_audit['platform_records'])
            assert any(item['action'] == 'task.resume' for item in resume_audit['platform_records'])
            for task_id in (start_only['id'], resume_only['id']):
                deadline = time.time() + 5
                while time.time() < deadline:
                    detail = http_json(base, f"/api/tasks/{task_id}")['task']
                    if detail['status'] in {'succeeded', 'failed', 'canceled', 'waiting_recovery'}:
                        break
                    time.sleep(0.1)
            deleted = http_json(base, f"/api/tasks/{created['id']}", 'DELETE')
            assert deleted['deleted'] is True
            listed = http_json(base, '/api/tasks')['tasks']
            assert all(item['id'] != created['id'] for item in listed)
        finally:
            server.shutdown()
            server.server_close()
            config_module.TASKS_FILE = old_tasks_file
            config_module.SETTINGS_FILE = old_settings_file
            server_module.run_curl_api_probe = old_probe



def test_http_api_user_task_scope_and_patch() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='simulator', host='127.0.0.1', port=0, workspace_root=Path(tmp) / 'codex')
        from app import config as config_module
        old_tasks_file = config_module.TASKS_FILE
        old_settings_file = config_module.SETTINGS_FILE
        config_module.TASKS_FILE = Path(tmp) / 'tasks.json'
        config_module.SETTINGS_FILE = Path(tmp) / 'settings.json'
        try:
            server = create_server(settings)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_address[1]}'

            def req(path, method='GET', payload=None, user='dev-a', role='user'):
                data = None if payload is None else json.dumps(payload).encode()
                request = urllib.request.Request(
                    base + path,
                    data=data,
                    method=method,
                    headers={'Content-Type': 'application/json', 'X-Codex-User': user, 'X-Codex-Role': role, 'X-Codex-Group': 'default'},
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    return json.loads(response.read().decode())

            created = req('/api/tasks', 'POST', {'title': 'scoped-task', 'prompt': 'hello', 'start_immediately': False})['task']
            assert created['status'] == 'pending'
            assert created['metadata']['user']['name'] == 'dev-a'
            assert '/users/dev-a/' in created['metadata']['workspace']['control_dir']
            listed = req('/api/tasks')['tasks']
            assert [item['id'] for item in listed] == [created['id']]
            other_listed = req('/api/tasks', user='dev-b')['tasks']
            assert other_listed == []
            patched = req(f"/api/tasks/{created['id']}", 'PATCH', {'prompt': 'updated prompt'}, user='dev-a')['task']
            assert patched['prompt'] == 'updated prompt'
            try:
                req(f"/api/tasks/{created['id']}", 'PATCH', {'prompt': 'bad'}, user='dev-b')
            except urllib.error.HTTPError as exc:
                assert exc.code == 403
            else:
                raise AssertionError('cross-user patch should be forbidden')
            try:
                req('/api/settings', 'POST', {'users_enabled': False}, user='dev-a', role='admin')
            except urllib.error.HTTPError as exc:
                assert exc.code == 403
            else:
                raise AssertionError('client supplied admin role should not grant platform settings access')
            for endpoint in ('/api/throughput/beast', '/api/throughput/config'):
                try:
                    req(endpoint, 'POST', {'enabled': True, 'throughput_max_concurrent': 99})
                except urllib.error.HTTPError as exc:
                    assert exc.code == 403
                else:
                    raise AssertionError('normal user must not change throughput settings')
            disabled = req('/api/settings', 'POST', {'users_enabled': False}, user='admin', role='admin')['settings']
            assert disabled['users_enabled'] is False
            unscoped = req('/api/tasks', user='dev-b')['tasks']
            assert any(item['id'] == created['id'] for item in unscoped)
        finally:
            server.shutdown()
            server.server_close()
            config_module.TASKS_FILE = old_tasks_file
            config_module.SETTINGS_FILE = old_settings_file


def test_http_api_platform_database_git_accounts_and_ops() -> None:
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        settings = Settings(mode='simulator', host='127.0.0.1', port=0, workspace_root=Path(tmp) / 'codex')
        from app import config as config_module
        old_tasks_file = config_module.TASKS_FILE
        old_settings_file = config_module.SETTINGS_FILE
        config_module.TASKS_FILE = Path(tmp) / 'tasks.json'
        config_module.SETTINGS_FILE = Path(tmp) / 'settings.json'
        try:
            server = create_server(settings)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_address[1]}'

            def req(path, method='GET', payload=None, user='admin', role='admin'):
                data = None if payload is None else json.dumps(payload).encode()
                request = urllib.request.Request(
                    base + path,
                    data=data,
                    method=method,
                    headers={'Content-Type': 'application/json', 'X-Codex-User': user, 'X-Codex-Role': role, 'X-Codex-Group': 'platform'},
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    return json.loads(response.read().decode())

            users = req('/api/users', 'POST', {'users': [{'name': 'admin', 'role': 'admin', 'group': 'platform'}, {'name': 'dev-a', 'role': 'user', 'group': 'team-a'}]})['users']
            assert any(user['name'] == 'dev-a' for user in users)
            account = req('/api/git-accounts', 'POST', {'owner': 'dev-a', 'provider': 'github', 'label': 'dev github', 'username': 'devhub', 'auth_type': 'secret_ref', 'secret_ref': 'k8s:git-dev/token', 'repo_scope': 'org/*'})['account']
            assert account['owner'] == 'dev-a'
            assert account['status'] == 'configured'
            dev_accounts = req('/api/git-accounts', user='dev-a', role='user')['accounts']
            assert [item['id'] for item in dev_accounts] == [account['id']]
            other_accounts = req('/api/git-accounts', user='dev-b', role='user')['accounts']
            assert other_accounts == []
            test_result = req(f"/api/git-accounts/{account['id']}/test", 'POST')['result']
            assert test_result['ok'] is True
            task = req(
                '/api/tasks',
                'POST',
                {'title': 'git-bound-task', 'prompt': 'hello', 'start_immediately': False, 'git_account_id': account['id']},
                user='dev-a',
                role='user',
            )['task']
            assert task['metadata']['git_account']['id'] == account['id']
            assert task['metadata']['git_account']['owner'] == 'dev-a'
            manifest = req(f"/api/tasks/{task['id']}/manifest", user='dev-a', role='user')['manifest']
            assert 'GITHUB_TOKEN' in manifest and 'GH_TOKEN' in manifest
            assert 'git-dev' in manifest and 'secretKeyRef' in manifest
            ssh_account = req('/api/git-accounts', 'POST', {'owner': 'dev-a', 'provider': 'ssh', 'label': 'dev ssh', 'username': 'git', 'auth_type': 'ssh_secret_ref', 'secret_ref': 'k8s-secret:git-ssh/id_rsa', 'repo_scope': 'git@github.com:org/*'})['account']
            assert ssh_account['status'] == 'configured'
            ssh_task = req(
                '/api/tasks',
                'POST',
                {'title': 'ssh-git-bound-task', 'prompt': 'hello', 'start_immediately': False, 'git_account_id': ssh_account['id']},
                user='dev-a',
                role='user',
            )['task']
            ssh_manifest = req(f"/api/tasks/{ssh_task['id']}/manifest", user='dev-a', role='user')['manifest']
            assert 'git-ssh-secret' in ssh_manifest
            assert 'secretName' in ssh_manifest and 'git-ssh' in ssh_manifest
            assert '/root/.ssh' in ssh_manifest and 'id_rsa' in ssh_manifest
            assert 'GIT_SSH_COMMAND' in ssh_manifest and 'StrictHostKeyChecking=no' in ssh_manifest
            assert '"name": "GITHUB_TOKEN"' not in ssh_manifest and '"name": "GH_TOKEN"' not in ssh_manifest
            try:
                req(
                    '/api/tasks',
                    'POST',
                    {'title': 'bad-git-bound-task', 'prompt': 'hello', 'start_immediately': False, 'git_account_id': account['id']},
                    user='dev-b',
                    role='user',
                )
            except urllib.error.HTTPError as exc:
                assert exc.code == 403
            else:
                raise AssertionError('cross-user git account binding should be forbidden')
            patched_task = req(f"/api/tasks/{task['id']}", 'PATCH', {'git_account_id': ''}, user='dev-a', role='user')['task']
            assert patched_task['metadata'].get('git_account') is None
            team_root = str(Path(tmp) / 'team-a-root')
            groups = req('/api/groups', 'POST', {'groups': [{'name': 'platform', 'description': 'admins', 'max_concurrent_tasks': 16}, {'name': 'team-a', 'description': 'apps', 'workspace_root': team_root, 'max_concurrent_tasks': 1}]})['groups']
            assert any(group['name'] == 'team-a' and group['max_concurrent_tasks'] == 1 and group['workspace_root'] == team_root for group in groups)
            team_workspace_task = req('/api/tasks', 'POST', {'title': 'team-workspace-task', 'prompt': 'hello', 'start_immediately': False}, user='dev-a', role='user')['task']
            assert f"{team_root}/dev-a/" in team_workspace_task['metadata']['workspace']['control_dir']
            browsed = req('/api/workspaces', user='dev-a', role='user')
            assert Path(browsed['root']).resolve() == (Path(team_root) / 'dev-a').resolve()
            running = req('/api/tasks', 'POST', {'title': 'team-a-running', 'prompt': 'hello'}, user='dev-a', role='user')['task']
            assert running['status'] == 'running'
            try:
                req('/api/tasks', 'POST', {'title': 'team-a-over-limit', 'prompt': 'hello'}, user='dev-a', role='user')
            except urllib.error.HTTPError as exc:
                assert exc.code == 409
            else:
                raise AssertionError('group concurrency limit should block normal users')
            admin_started = req('/api/tasks', 'POST', {'title': 'admin-override-team-a', 'prompt': 'hello', 'user': {'name': 'dev-a', 'role': 'user', 'group': 'team-a'}})['task']
            assert admin_started['status'] == 'running'
            try:
                req('/api/groups', 'POST', {'groups': [{'name': 'platform', 'description': 'admins', 'max_concurrent_tasks': 16}]})
            except urllib.error.HTTPError as exc:
                assert exc.code == 409
            else:
                raise AssertionError('referenced groups should not be removable')
            groups_with_unused = req('/api/groups', 'POST', {'groups': groups + [{'name': 'unused', 'description': 'temporary', 'max_concurrent_tasks': 1}]})['groups']
            assert any(group['name'] == 'unused' for group in groups_with_unused)
            groups = req('/api/groups', 'POST', {'groups': groups})['groups']
            assert not any(group['name'] == 'unused' for group in groups)
            rule = req('/api/alert-rules', 'POST', {'name': 'Any git account', 'metric': 'database.git_accounts', 'operator': '>', 'threshold': 0, 'severity': 'info', 'enabled': True})['rule']
            assert rule['metric'] == 'database.git_accounts'
            alerts = req('/api/alerts')['alerts']
            assert any(alert['rule_id'] == rule['id'] for alert in alerts)
            target_alert = next(alert for alert in alerts if alert['rule_id'] == rule['id'])
            acked = req(f"/api/alerts/{target_alert['id']}/ack", 'POST')['alert']
            assert acked['status'] == 'acknowledged'
            ops = req('/api/ops')
            assert ops['database']['users'] >= 2
            assert ops['database']['groups'] >= 2
            assert ops['database']['git_accounts'] == 2
            assert ops['database']['alert_rules'] >= 1
            assert any(item['user'] == 'dev-a' and item['group'] == 'team-a' and item['limit'] == 1 for item in ops['group_capacity'])
            assert ops['database_health']['ok'] is True
            health = req('/api/database/health')['database']
            assert health['ok'] is True
            assert health['tables']['git_accounts'] == 2
            audit = req('/api/platform-audit')['records']
            assert any(item['action'] == 'git_account.upsert' for item in audit)
            assert any(item['action'] == 'git_account.test' for item in audit)
            assert any(item['action'] == 'alert.ack' for item in audit)
            task_audit = req(f"/api/platform-audit?target_type=task&target_id={task['id']}")['records']
            assert any(item['action'] == 'task.create' for item in task_audit)
            deleted = req(f"/api/git-accounts/{account['id']}", 'DELETE')['deleted']
            assert deleted is True
            ssh_deleted = req(f"/api/git-accounts/{ssh_account['id']}", 'DELETE')['deleted']
            assert ssh_deleted is True
        finally:
            server.shutdown()
            server.server_close()
            config_module.TASKS_FILE = old_tasks_file
            config_module.SETTINGS_FILE = old_settings_file


def main() -> None:
    test_simulator_and_manifest()
    test_local_mac_worker_and_webui_chain()
    test_local_mac_native_worker_process_without_api()
    test_detectors()
    test_latest_models_reasoning_fast_and_mac_modes()
    test_http_terminal_continue_uses_source_session()
    test_shared_session_policy_stall_applies_to_all_backends()
    test_local_win_native_beast_recovery_chain()
    test_recovery_command_keeps_supported_exec_flags()
    test_watchdog_detects_stale_subagent_goal_signal()
    test_local_recoverable_restart_succeeds()
    test_local_goal_success_waits_for_resume()
    test_local_goal_explicit_completion_is_succeeded()
    test_imported_goal_blocked_resumes_with_goal_command()
    test_simulator_goal_success_waits_for_resume()
    test_recovery_batch_limit_and_window_math()
    test_recovery_window_deduplicates_projects()
    test_kubectl_watcher_updates_traffic()
    test_kubectl_missing_pod_waits_for_recovery()
    test_kubectl_interrupted_exit_waits_for_recovery()
    test_kubectl_goal_success_waits_for_resume()
    test_kubectl_stale_goal_success_is_canceled_for_fresh_task()
    test_kubectl_running_stale_goal_is_canceled_for_fresh_task()
    test_kubectl_start_recoverable_error_waits_for_recovery()
    test_pending_unschedulable_triggers_node_command()
    test_metrics_summary()
    test_http_api_settings_logs_delete_and_stats()
    test_http_api_user_task_scope_and_patch()
    test_http_api_platform_database_git_accounts_and_ops()
    print('smoke ok')


if __name__ == '__main__':
    main()
