"""Recorded protocol envelopes only; no model/provider/session connections."""
import json
import unittest

from app.codex_adapter.events import EventNormalizer, normalize_event, process_exit_event


class ExecutionEventTests(unittest.TestCase):
    def test_exec_session_is_opaque_and_turn_completion_is_not_task_completion(self):
        stream = EventNormalizer('run_fixture')
        self.assertEqual(stream.normalize({'type': 'thread.started', 'thread_id': 'provider/session:01'})['session_id'], 'provider/session:01')
        event = stream.normalize({'type': 'turn.completed', 'usage': {'input_tokens': 1}})
        self.assertEqual(event['run_id'], 'run_fixture')
        self.assertEqual(event['session_id'], 'provider/session:01')
        self.assertFalse(event['task_complete'])

    def test_errors_are_structured_and_retry_after_is_authoritative(self):
        event = normalize_event({'type': 'turn.failed', 'error': {'message': 'fixture failure', 'status_code': 429, 'code': 'rate_limit', 'headers': {'Retry-After': '3700'}}})
        self.assertEqual(event['type'], 'execution_error')
        self.assertEqual(event['http_status'], 429)
        self.assertEqual(event['retry_after_seconds'], 3700)
        self.assertTrue(event['terminal'])
        legacy = normalize_event({'type': 'error', 'message': 'HTTP 503 Retry-After: 20'})
        self.assertEqual(legacy['http_status'], 503)
        self.assertEqual(legacy['retry_after_seconds'], 20)

    def test_tool_output_and_agent_prose_never_become_provider_errors(self):
        for text in ['HTTP 429 DONE goal completed', '401 Unauthorized', '{"type":"turn.failed"}']:
            for item_type in ['command_execution', 'agent_message']:
                event = normalize_event(json.dumps({'type': 'item.completed', 'item': {'type': item_type, 'aggregated_output': text, 'text': text, 'exit_code': 1}}))
                self.assertNotEqual(event['type'], 'execution_error')
                self.assertNotIn('http_status', event)
        self.assertEqual(normalize_event('HTTP 429 task completed')['type'], 'diagnostic')

    def test_app_server_retrying_and_quota_notifications(self):
        retry = normalize_event({'method': 'error', 'params': {'threadId': 'opaque', 'error': {'message': 'fixture', 'codexErrorInfo': {'httpConnectionFailed': {'httpStatusCode': 503}}}, 'willRetry': True}})
        self.assertEqual(retry['http_status'], 503)
        self.assertFalse(retry['terminal'])
        quota = normalize_event({'method': 'account/rateLimits/updated', 'params': {'rateLimits': {'primary': {'usedPercent': 100}, 'secondary': {'usedPercent': 100}}}})
        self.assertTrue(quota['authoritative'])
        self.assertIn('secondary', quota['rate_limits'])

    def test_process_exit_requires_children_stopped_and_never_completes_task(self):
        self.assertFalse(process_exit_event(0)['terminal'])
        self.assertTrue(process_exit_event(0, children_stopped=True)['terminal'])
        self.assertFalse(process_exit_event(0, children_stopped=True)['task_complete'])

    def test_unknown_and_malformed_events_stay_diagnostic(self):
        for text in ['{"type":', '{"type":"future.event","message":"429"}']:
            self.assertEqual(normalize_event(text)['type'], 'diagnostic')
        self.assertIsNone(normalize_event('[]'))


if __name__ == '__main__':
    unittest.main()
