"""Framework contracts independent of any future server wire protocol."""
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.capacity_provider import CapacitySnapshot, MemoryCapacityProvider, DisconnectedCapacityProvider, capacity_decision
from app.event_stream import present_event
from app.runner import TaskManager
from app.state import TaskStore


class FrameworkTests(unittest.TestCase):
    def test_capacity_revision_freshness_and_units(self):
        provider = MemoryCapacityProvider()
        now = time.time()
        self.assertTrue(provider.publish(CapacitySnapshot(2, now-1, now+60, 3)))
        self.assertFalse(provider.publish(CapacitySnapshot(1, now-1, now+60, 99)))
        self.assertEqual(capacity_decision(provider, active=1, maximum=8)['available'], 3)
        with patch('app.capacity_provider.time.time', return_value=now+61):
            self.assertEqual(capacity_decision(provider, active=1, maximum=8)['available'], 0)
        with self.assertRaises(ValueError):
            provider.publish(CapacitySnapshot(3, now-1, now+60, 3, unit='requests'))
        self.assertEqual(capacity_decision(DisconnectedCapacityProvider(), active=1, maximum=2)['available'], 1)

    def test_stream_resume_gap_bounds_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tasks.json'
            store = TaskStore(path)
            task = store.create_task('test', 'goal')
            initial = store.read_stream(task.id)
            self.assertEqual(store.read_stream(task.id, initial['cursor'])['events'], [])
            store.add_log_event(task.id, 'new line')
            self.assertEqual(len(store.read_stream(task.id, initial['cursor'])['events']), 1)
            for _ in range(90):
                store.add_log_event(task.id, '文' * 20000)
            result = store.read_stream(task.id, initial['cursor'])
            self.assertTrue(result['gap'])
            self.assertLessEqual(len(result['events']), 80)
            self.assertLessEqual(sum(len(json.dumps(e.to_dict(), ensure_ascii=False).encode()) for e in store.get_task(task.id).events), 262144)
            self.assertTrue(result['events'][-1]['metadata']['truncated'])
            store.flush()
            reopened = TaskStore(path)
            self.assertEqual(reopened.read_stream(task.id, result['cursor'])['events'], [])

    def test_known_jsonl_and_unknown_output(self):
        event = {'message': json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'done'}})}
        self.assertEqual(present_event(event)['kind'], 'assistant')
        self.assertEqual(present_event(event)['text'], 'done')
        self.assertEqual(present_event({'message':'<script>unknown</script>'})['text'], '<script>unknown</script>')
        self.assertEqual(present_event({'message':'[1, 2]'})['kind'], 'output')

    def test_atomic_starts_and_canceled_task(self):
        with tempfile.TemporaryDirectory() as directory:
            store = TaskStore(Path(directory) / 'tasks.json')
            manager = TaskManager.__new__(TaskManager)
            manager.store = store
            manager._admission_lock = threading.RLock()
            manager._throughput_sched = SimpleNamespace(max_concurrent=1)
            manager.capacity_provider = DisconnectedCapacityProvider()
            calls = []
            def start(task_id):
                time.sleep(.01)
                calls.append(task_id)
                return store.transition_task(task_id, 'running')
            manager._start_admitted_task = start
            first = store.create_task('first', 'goal')
            second = store.create_task('second', 'goal')
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(manager.start_task, [first.id] * 8))
            self.assertEqual(calls, [first.id])
            with self.assertRaises(ValueError):
                manager.start_task(second.id)
            store.transition_task(second.id, 'canceled')
            manager.start_task(second.id)
            self.assertEqual(calls, [first.id])
            store.flush()


if __name__ == '__main__':
    unittest.main()
