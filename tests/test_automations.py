"""Scheduling contracts run against isolated SQLite and simulator HTTP only."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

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

    def test_interval_runs_only_for_the_requested_number_of_slots(self):
        plan = self.store.save('admin', {**self.base, 'kind': 'interval', 'interval_hours': 1/60, 'max_runs': 2})
        first = plan['start_at']
        self.assertEqual([e['at'] for e in self.store.calendar('admin', first - 1, first + 3600)], [first, first + 60])
        dispatched = []

        def dispatch(_plan, run):
            dispatched.append(run['scheduled_at'])
            self.store.finish(run['id'], 'submitted')

        for at in (first, first + 60, first + 120):
            self.store.tick(dispatch, at)
        self.assertEqual(dispatched, [first, first + 60])
        self.assertIsNone(self.store.get('admin', plan['id'])['next_at'])
        for invalid in (0, 2.5, True, 1001):
            with self.assertRaises(ValueError):
                self.store.save('admin', {**self.base, 'kind': 'interval', 'max_runs': invalid})

    def test_unlimited_legacy_interval_is_migrated_from_its_next_slot(self):
        plan = self.store.save('admin', {**self.base, 'kind': 'interval', 'interval_hours': 1})
        at = plan['start_at'] + 7200
        with self.store.connect() as db:
            db.execute("UPDATE automations SET next_at=?, spec=json_remove(spec,'$.max_runs') WHERE id=?", (at, plan['id']))
        reopened = AutomationStore(self.store.path)
        self.assertEqual([event['at'] for event in reopened.calendar('admin', at - 1, at + 12000)], [at, at + 3600, at + 7200])

    def test_restart_holds_overdue_future_and_expired_plans_until_decision(self):
        now = time.time()
        with patch('app.automations.time.time', return_value=now - 7200):
            old = self.store.save('admin', {**self.base, 'start_at': now - 3600})
            expired = self.store.save('admin', {**self.base, 'start_at': now - 1800, 'end_at': now - 1500})
        future = self.store.save('admin', self.base)
        restarted = AutomationStore(self.store.path)
        restarted.hold_existing()
        recovery = restarted.recovery('admin')
        self.assertEqual({s['id'] for s in recovery['plans']}, {old['id'], expired['id'], future['id']})
        self.assertEqual(restarted.recovery('other')['plans'], [])
        dispatched = []
        dispatch = lambda spec, run: (dispatched.append(spec['id']), restarted.finish(run['id'], 'submitted'))
        restarted.tick(dispatch, now)
        self.assertEqual(dispatched, [])
        self.assertEqual(restarted.runs('admin'), [])
        self.assertEqual(restarted.calendar('admin', now, now + 7200), [])
        with self.assertRaisesRegex(ValueError, '先确认'):
            restarted.manual('admin', future['id'], dispatch)
        self.assertEqual(restarted.confirm_recovery('admin', recovery['id'], 'continue', restarted.cancel), {'continued': 3})
        restarted.tick(dispatch, now)
        self.assertEqual(dispatched, [old['id']])
        self.assertEqual(restarted.get('admin', future['id'])['next_at'], future['start_at'])
        self.assertEqual(next(r for r in restarted.runs('admin') if r['automation_id'] == expired['id'])['state'], 'skipped')
        self.assertEqual(restarted.confirm_recovery('admin', recovery['id'], 'cancel', restarted.cancel), set())
        self.assertEqual(len(restarted.list('admin')), 3)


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

    def test_goal_setting_reaches_manual_and_scheduled_runs(self):
        control = self.server.control
        self.api('/api/automations', method='DELETE')
        for fields, expected in [
            ({}, True),
            ({'auto_continue_goal': False}, False),
            ({'auto_continue_goal': False, 'prompt': '/goal Simulator only'}, True),
        ]:
            with self.subTest(fields=fields):
                status, data = self.api('/api/automations', {**self.payload(), 'start_at': time.time() + 0.3, **fields})
                self.assertEqual(status, 200, data)
                plan = data['automation']
                self.addCleanup(self.api, f"/api/automations/{plan['id']}", method='DELETE')
                self.assertEqual(plan['auto_continue_goal'], expected)
                self.assertEqual(self.api(f"/api/automations/{plan['id']}/run", {})[0], 200)
                runs = self.api('/api/automations')[1]['runs']
                run = next(run for run in runs if run['automation_id'] == plan['id'] and run['trigger'] == 'manual')
                task = control.store.get_task(run['task_id'])
                self.assertEqual(task.metadata['auto_continue_goal'], expected)
                self.assertEqual(task.metadata['auto_restart'], expected)
                self.assertEqual(control.manager.execution_prompt(task), '/goal Simulator only' if expected else 'Simulator only')
                control.manager.stop_task(task.id)
                time.sleep(max(0, plan['start_at'] - time.time()))
                control.automations.tick(control._dispatch_automation)
                runs = self.api('/api/automations')[1]['runs']
                scheduled = next(run for run in runs if run['automation_id'] == plan['id'] and run['trigger'] == 'schedule')
                task = control.store.get_task(scheduled['task_id'])
                self.assertEqual(task.metadata['auto_continue_goal'], expected)
                if expected:
                    deadline = time.monotonic() + 3
                    while control.store.get_task(task.id).status == 'running' and time.monotonic() < deadline:
                        time.sleep(0.05)
                    waiting = control.store.get_task(task.id)
                    self.assertEqual(waiting.status, 'waiting_recovery')
                    self.assertTrue(waiting.metadata['runtime']['goal_continuation_pending'])
                    control.store.patch_task(task.id, metadata={'runtime': {'next_retry_at': 0}})
                    control._recovery_tick()
                    resumed = control.store.get_task(task.id)
                    self.assertEqual(resumed.status, 'running')
                    self.assertEqual(resumed.metadata['runtime']['continuation_count'], 1)
                    self.assertEqual(resumed.metadata['runtime']['error_retry_count'], 0)
                self.api(f"/api/automations/{plan['id']}", method='DELETE')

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

    def test_cancel_restart_plans_leaves_new_plans_and_bulk_cancel_stops_runs(self):
        control = self.server.control
        self.api('/api/automations', method='DELETE')
        old = self.api('/api/automations', self.payload())[1]['automation']
        control.automations.hold_existing()
        new = self.api('/api/automations', {**self.payload(), 'title': 'New active task'})[1]['automation']
        recovery = self.api('/api/automations/recovery')[1]
        self.assertEqual([p['id'] for p in recovery['plans']], [old['id']])
        self.assertEqual(self.api('/api/automations/recovery', {'id': recovery['id'], 'decision': 'cancel'}), (200, {'canceled': 1, 'stopped': 0}))
        self.assertEqual([p['id'] for p in self.api('/api/automations')[1]['automations']], [new['id']])
        self.assertEqual(self.api('/api/automations/' + new['id'] + '/run', {})[0], 200)
        self.assertEqual(self.api('/api/automations', method='DELETE'), (200, {'canceled': 1, 'stopped': 1}))
        state = self.api('/api/automations')[1]
        self.assertEqual(state['automations'], [])
        self.assertEqual(state['runs'][0]['status'], 'canceled')

    def test_interrupted_run_is_restored_once_only_after_confirmation(self):
        control = self.server.control
        self.api('/api/automations', method='DELETE')
        plan = self.api('/api/automations', self.payload())[1]['automation']
        self.assertEqual(self.api(f"/api/automations/{plan['id']}/run", {})[0], 200)
        original = self.api('/api/automations')[1]['runs'][0]
        control._interrupt_automations('automation_service_stopped')
        control._interrupt_automations('automation_service_restarted')
        control.automations.hold_existing()
        control.automations.tick(control._dispatch_automation)
        state = self.api('/api/automations')[1]
        self.assertEqual([r['status'] for r in state['runs'] if r['automation_id'] == plan['id']], ['claimed', 'interrupted'])
        self.assertTrue(state['recovery']['plans'][0]['interrupted'])
        self.assertEqual(self.api('/api/automations/recovery', {'id': state['recovery']['id'], 'decision': 'continue'}), (200, {'continued': 1}))
        control.automations.tick(control._dispatch_automation)
        control.automations.tick(control._dispatch_automation)
        attempts = self.api('/api/automations')[1]['runs']
        self.assertEqual(len(attempts), len(state['runs']))
        self.assertEqual(attempts[0]['trigger'], 'recovery')
        self.assertNotEqual(attempts[0]['task_id'], original['task_id'])
        self.api('/api/automations', method='DELETE')

    def test_same_project_waits_instead_of_skipping_one_time_tasks(self):
        control = self.server.control
        self.api('/api/automations', method='DELETE')
        first, second = [self.api('/api/automations', self.payload())[1]['automation'] for _ in range(2)]
        for plan in (first, second):
            self.assertEqual(self.api(f"/api/automations/{plan['id']}/run", {})[0], 200)
        waiting, running = self.api('/api/automations')[1]['runs'][:2]
        self.assertEqual(waiting['status'], 'claimed')
        self.assertIn('等待同项目', waiting['message'])
        control.manager.stop_task(running['task_id'])
        control._automation_retry_at.clear()
        control.automations.tick(control._dispatch_automation)
        self.assertEqual(self.api('/api/automations')[1]['runs'][0]['status'], 'running')
        self.assertEqual(self.api(f"/api/automations/{second['id']}", method='DELETE')[1]['stopped'], 1)


if __name__ == '__main__':
    unittest.main()
