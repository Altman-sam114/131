"""Scheduling contracts run against isolated SQLite and simulator HTTP only."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.automations import AutomationStore, next_occurrence, normalize
from app.config import Settings
from app.server import create_server


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.store = AutomationStore(self.root / 'automations.db')
        self.base = dict(title='Plan', prompt='Test only', project_dir=str(self.root),
                         model='gpt-5.6-luna', kind='once', timezone='Asia/Taipei',
                         start_at=time.time() + 3600)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reschedule_preserves_paused_state_and_content(self):
        plan = self.store.save('admin', {**self.base, 'enabled': False, 'run_for_seconds': 1200})
        updated = self.store.save('admin', {'start_at': plan['start_at'] + 7200}, plan['id'], expected_updated_at=plan['updated_at'])
        self.assertFalse(updated['enabled'])
        self.assertEqual(updated['run_for_seconds'], 1200)
        self.assertEqual(updated['prompt'], plan['prompt'])
        self.assertEqual(updated['next_at'], updated['start_at'])

    def test_stale_edits_do_not_overwrite_other_window(self):
        plan = self.store.save('admin', self.base)
        latest = self.store.save('admin', {'title': 'Changed elsewhere'}, plan['id'])
        with self.assertRaisesRegex(ValueError, '其他窗口'):
            self.store.save('admin', {'start_at': plan['start_at'] + 500}, plan['id'], expected_updated_at=plan['updated_at'])
        self.assertEqual(self.store.get('admin', plan['id']), latest)

    def test_batch_can_contain_one_or_twelve_tasks_and_is_atomic(self):
        one = self.store.create_batch('admin', [self.base])
        self.assertEqual(len(one), 1)
        twelve = self.store.create_batch('admin', [{**self.base, 'title': str(i), 'start_at': self.base['start_at'] + i*3600} for i in range(12)])
        self.assertEqual(len(twelve), 12)
        with self.assertRaises(ValueError):
            self.store.create_batch('admin', [self.base, {**self.base, 'prompt': ''}])
        self.assertEqual(len(self.store.list('admin')), 13)

    def test_old_occurrence_is_removed_and_new_occurrence_is_dispatched(self):
        plan = self.store.save('admin', self.base)
        new_at = plan['start_at'] + 7200
        self.store.save('admin', {'start_at': new_at}, plan['id'])
        events = self.store.calendar('admin', plan['start_at'] - 60, new_at + 60)
        self.assertEqual([x['at'] for x in events], [new_at])
        dispatched = []
        self.store.tick(lambda spec, run: dispatched.append(run), plan['start_at'] + 1)
        self.assertEqual(dispatched, [])
        self.store.tick(lambda spec, run: dispatched.append(run), new_at + 1)
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0]['scheduled_at'], new_at)

    def test_invalid_weekly_and_ended_plans_are_rejected(self):
        with self.assertRaises(ValueError):
            normalize({**self.base, 'kind': 'weekly', 'weekdays': []})
        with self.assertRaises(ValueError):
            self.store.save('admin', {**self.base, 'end_at': self.base['start_at'] - 1})
        spec = normalize({**self.base, 'kind': 'interval', 'interval_hours': 5})
        self.assertEqual(next_occurrence(spec, spec['start_at']), spec['start_at'] + 18000)


class AutomationHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name).resolve()
        cls.root = root

        class TestSettings(Settings):
            @property
            def data_dir(self): return root
            @property
            def tasks_file(self): return root / 'tasks.json'
            @property
            def settings_file(self): return root / 'settings.json'

        (root / 'settings.json').write_text(json.dumps({'throughput_scheduler_enabled': False, 'api_key_monitor_enabled': False, 'auto_recover_enabled': False, 'use_external_codex_config': False}))
        cls.server = create_server(TestSettings(mode='simulator', port=0, workspace_root=root, local_folder_roots=[root], docker_mode_enabled=False, auto_restart_enabled=False))
        cls.server.control._scheduler_stop.set()
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.control._throughput_stop.set()
        cls.server.control.manager._session_health_stop.set()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.server.control.store.flush()
        cls.tmp.cleanup()

    def api(self, path, body=None, method=None, user='admin'):
        req = Request(self.url + path, data=json.dumps(body).encode() if body is not None else None,
                      method=method or ('POST' if body is not None else 'GET'),
                      headers={'Content-Type': 'application/json', 'X-Codex-User': user})
        try:
            with urlopen(req, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, json.load(exc)

    def payload(self):
        return dict(title='HTTP plan', prompt='Simulator only', project_dir=str(self.root), model='gpt-5.6-luna', kind='once', start_at=time.time()+3600)

    def test_version_guard_survives_http_normalization(self):
        status, data = self.api('/api/automations', self.payload())
        self.assertEqual(status, 200, data)
        plan = data['automation']
        path = '/api/automations/' + plan['id']
        self.assertEqual(self.api(path, {'title': 'Other window'}, 'PATCH')[0], 200)
        status, data = self.api(path, {'start_at': plan['start_at']+3600, 'expected_updated_at': plan['updated_at']}, 'PATCH')
        self.assertEqual(status, 400, data)
        self.assertIn('其他窗口', str(data))

    def test_batch_limits_permissions_and_invalid_item_atomicity(self):
        self.assertEqual(self.api('/api/automations/batch', {'items': []})[0], 400)
        self.assertEqual(self.api('/api/automations/batch', {'items': [self.payload()]*13})[0], 400)
        self.assertEqual(self.api('/api/automations', self.payload(), user='developer')[0], 403)
        before = len(self.api('/api/automations')[1]['automations'])
        self.assertEqual(self.api('/api/automations/batch', {'items': [self.payload(), {**self.payload(), 'prompt': ''}]})[0], 400)
        self.assertEqual(len(self.api('/api/automations')[1]['automations']), before)
        status, data = self.api('/api/automations/batch', {'items': [self.payload()]*12})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data['automations']), 12)


if __name__ == '__main__':
    unittest.main()
