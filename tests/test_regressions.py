"""Deterministic regression checks for the control-plane refactor."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from http.server import ThreadingHTTPServer
from urllib.request import urlopen
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.state import TaskStore
from app.throughput_scheduler import ThroughputScheduler
from app.server import ControlPlane, make_handler, save_ui_settings, load_ui_settings
from app.config import Settings
from app.runner import TaskManager


class SchedulerTests(unittest.TestCase):
    def test_reapplying_mode_preserves_window_and_backoff(self):
        s = ThroughputScheduler()
        s.on_success()
        window = s.cwnd
        s.set_beast_mode(False)
        self.assertEqual(s.cwnd, window)
        s.on_congestion()
        pause = s.pause_until
        s.set_beast_mode(False)
        self.assertEqual(s.pause_until, pause)
        self.assertFalse(s.should_start_more(0))

    def test_minimum_never_overrides_ceiling(self):
        s = ThroughputScheduler(max_concurrent=3, min_concurrent=20)
        self.assertEqual(s.desired_concurrency, 3)
        s.set_max_concurrent(2)
        s.set_min_concurrent(30)
        self.assertEqual(s.desired_concurrency, 2)
        s.set_beast_mode(True)
        self.assertFalse(s.should_start_more(2))

    def test_task_churn_does_not_corrupt_throughput(self):
        s = ThroughputScheduler()
        def sample(*pairs):
            return s.record_sample([{'task_id': key, 'tokens': value, 'status': 'running'} for key, value in pairs])
        with patch('app.throughput_scheduler.time.monotonic', side_effect=[0, 2, 4, 6, 8]):
            sample(('a', 1000), ('b', 100))
            self.assertEqual(sample(('b', 140))['current_throughput'], 20)
            self.assertEqual(sample(('b', 180), ('c', 9000))['current_throughput'], 20)
            self.assertEqual(sample(('b', 0), ('c', 9040))['current_throughput'], 20)
            self.assertEqual(sample(('b', 10), ('c', 9060))['current_throughput'], 15)

    def test_reset_rebaselines_samples(self):
        s = ThroughputScheduler()
        s.record_sample([{'task_id': 'a', 'tokens': 400}])
        s.reset()
        result = s.record_sample([{'task_id': 'a', 'tokens': 900}])
        self.assertEqual(result['current_throughput'], 0)
        self.assertEqual(result['sample_count'], 1)

    def control(self, tasks, beast=False):
        c = ControlPlane.__new__(ControlPlane)
        c.settings = SimpleNamespace(mode='local-mac')
        c.ui_settings = {'throughput_max_concurrent': 2, 'throughput_min_concurrent': 1,
                         'throughput_beast_mode': beast, 'local_keep_one_running': True}
        c.store = SimpleNamespace(list_tasks=lambda **kwargs: tasks)
        c.manager = SimpleNamespace(_throughput_sched=ThroughputScheduler(max_concurrent=2), start_task=Mock(), stop_task=Mock())
        return c

    def test_pending_tasks_do_not_consume_running_slots(self):
        c = self.control([{'id': 'a', 'status': 'pending'}, {'id': 'b', 'status': 'pending'}])
        c._throughput_tick()
        c.manager.start_task.assert_called_once_with('a')

    def test_beast_only_fills_available_slots(self):
        c = self.control([{'id': 'live', 'status': 'running'}] + [{'id': str(i), 'status': 'pending'} for i in range(8)], beast=True)
        c._throughput_tick()
        c.manager.start_task.assert_called_once_with('0')

    def test_queued_task_not_started_twice(self):
        c = self.control([{'id': 'queued', 'status': 'queued'}], beast=True)
        c._throughput_tick()
        c.manager.start_task.assert_not_called()

    def test_keep_one_does_not_bypass_backoff(self):
        c = self.control([{'id': 'a', 'status': 'pending'}])
        c.manager._throughput_sched.on_congestion()
        c._throughput_tick()
        c.manager.start_task.assert_not_called()


class StateTests(unittest.TestCase):
    def test_read_snapshots_do_not_mutate_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = TaskStore(Path(tmp) / 'tasks.json')
            t = s.create_task('task', 'prompt', metadata={'runtime': {'tokens': 2}})
            snapshot = s.list_tasks()[0]
            snapshot['metadata']['runtime']['tokens'] = 999
            detail = s.get_task_detail(t.id)
            detail['metadata']['runtime']['tokens'] = 888
            detail['events'].clear()
            self.assertEqual(s.get_task(t.id).metadata['runtime']['tokens'], 2)
            self.assertTrue(s.get_task(t.id).events)

    def test_final_buffered_log_is_flushed_without_another_write(self):
        with tempfile.TemporaryDirectory() as tmp, patch('app.state.LOG_FLUSH_INTERVAL_SECONDS', .05):
            path = Path(tmp) / 'tasks.json'
            s = TaskStore(path)
            t = s.create_task('task', 'prompt')
            s.add_log_event(t.id, 'last buffered line')
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                data = json.loads(path.read_text())
                if any(e['message'] == 'last buffered line' for e in data['tasks'][0]['events']):
                    break
                time.sleep(.01)
            else:
                self.fail('final log remained buffered')
            s.flush()

    def test_forced_transition_includes_buffered_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tasks.json'
            s = TaskStore(path)
            t = s.create_task('task', 'prompt')
            s.add_log_event(t.id, 'buffered')
            s.transition_task(t.id, 'running')
            saved = TaskStore(path).get_task_detail(t.id)
            self.assertEqual(saved['status'], 'running')
            self.assertTrue(any(e['message'] == 'buffered' for e in saved['events']))
            self.assertIsNone(s._flush_timer)


class SettingsTests(unittest.TestCase):
    def test_partial_settings_and_invalid_bounds(self):
        with tempfile.TemporaryDirectory() as tmp, patch('app.config.SETTINGS_FILE', Path(tmp) / 'settings.json'):
            settings = Settings(mode='simulator')
            save_ui_settings(settings, {'default_model': 'gpt-5.6-sol', 'throughput_max_concurrent': 3})
            saved = save_ui_settings(settings, {'stats_window': '30m'})
            self.assertEqual(saved['default_model'], 'gpt-5.6-sol')
            self.assertEqual(saved['throughput_max_concurrent'], 3)
            before = settings.settings_file.read_bytes()
            for payload in ({'throughput_probe_interval': -1}, {'throughput_min_concurrent': 8},
                            {'throughput_probe_interval': 1.5}, {'throughput_max_concurrent': None}):
                with self.assertRaises(ValueError):
                    save_ui_settings(settings, payload)
                self.assertEqual(settings.settings_file.read_bytes(), before)

    def test_concurrent_partial_saves_preserve_both_fields(self):
        with tempfile.TemporaryDirectory() as tmp, patch('app.config.SETTINGS_FILE', Path(tmp) / 'settings.json'):
            from concurrent.futures import ThreadPoolExecutor
            settings = Settings(mode='simulator')
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [pool.submit(save_ui_settings, settings, change) for change in (
                    {'default_model': 'gpt-5.6-sol'}, {'stats_window': '30m'})]
                for result in results:
                    result.result()
            saved = load_ui_settings(settings)
            self.assertEqual(saved['default_model'], 'gpt-5.6-sol')
            self.assertEqual(saved['stats_window'], '30m')


class RunnerTests(unittest.TestCase):
    def test_docker_progress_only_grows_window_when_tokens_advance(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / 'tasks.json')
            task = store.create_task('task', 'prompt', metadata={
                'container_name': 'mock', 'runtime': {'tokens': 10, 'container_status': 'running'}})
            manager = TaskManager.__new__(TaskManager)
            manager.store = store
            manager.settings = SimpleNamespace(poll_interval_seconds=.01)
            manager._stops = {task.id: SimpleNamespace(wait=Mock(side_effect=[False, False, True]))}
            manager._docker_exec = SimpleNamespace(
                inspect=Mock(return_value={'status': 'running'}), logs=Mock(return_value=''),
                token_count=Mock(side_effect=[20, 20]))
            manager._throughput_sched = SimpleNamespace(on_success=Mock(), record_sample=Mock())
            manager._watch_docker(task.id)
            manager._throughput_sched.on_success.assert_called_once()
            manager._throughput_sched.record_sample.assert_not_called()
            store.flush()


class StaticTests(unittest.TestCase):
    def test_sibling_directory_cannot_escape_web_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'web').mkdir()
            (root / 'web-private').mkdir()
            (root / 'web' / 'index.html').write_text('ok')
            (root / 'web-private' / 'secret').write_text('private')
            with patch('app.server.WEB_ROOT', root / 'web'):
                server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(SimpleNamespace()))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'
                try:
                    self.assertEqual(urlopen(base + '/').read(), b'ok')
                    with self.assertRaises(HTTPError) as caught:
                        urlopen(base + '/../web-private/secret')
                    self.assertEqual(caught.exception.code, 404)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()


if __name__ == '__main__':
    unittest.main(verbosity=2)
