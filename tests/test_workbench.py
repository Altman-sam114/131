"""End-to-end workbench contracts using isolated real processes and HTTP."""
import json
import shlex
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from unittest.mock import patch

from app.config import Settings
from app.server import create_server
from app.workbench import build_workbench, control_policy
from app.session_policy import detect_session_id


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        class TestSettings(Settings):
            @property
            def data_dir(self): return root
            @property
            def tasks_file(self): return root/'tasks.json'
            @property
            def settings_file(self): return root/'settings.json'
        (root/'settings.json').write_text(json.dumps({'throughput_scheduler_enabled':False, 'api_key_monitor_enabled':False, 'auto_recover_enabled':False, 'use_external_codex_config':False, 'local_docker_mode':False}))
        self.root = root
        self.server = create_server(TestSettings(mode='local',port=0,workspace_root=root,local_folder_roots=[root],docker_mode_enabled=False,auto_restart_enabled=False,session_health_interval_seconds=60))
        self.control = self.server.control
        self.control._scheduler_stop.set() # tests explicitly tick simulated wall time
        self.thread = threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        for task in self.control.store.project_tasks():
            if task['status'] in {'running','pending','waiting_recovery','queued'}:
                self.control.manager.stop_task(task['id'])
        self.control._throughput_stop.set();self.control.manager._session_health_stop.set()
        self.server.shutdown();self.server.server_close();self.thread.join()
        self.control.store.flush();self.tmp.cleanup()

    def api(self,path,body=None,method=None,user='admin'):
        request=Request(self.base+path, data=json.dumps(body).encode() if body is not None else None, method=method or ('POST' if body is not None else 'GET'),headers={'Content-Type':'application/json','X-Codex-User':user})
        try:
            with urlopen(request,timeout=5) as response:return response.status,json.load(response)
        except HTTPError as exc:return exc.code,json.load(exc)

    def task(self, **kwargs):
        payload={'title':'contract','prompt':'hello','managed':False,'command':shlex.join([sys.executable,'-c','import time; print("ready",flush=True); time.sleep(20)']), 'auto_restart':False,'workspace':{'project_dir':str(self.root),'auto_create':False},**kwargs}
        code,data=self.api('/api/tasks',payload);self.assertEqual(code,200,data);return data['task']

    def test_project_registration_and_ownership(self):
        code,data=self.api('/api/projects',{'path':str(self.root)})
        self.assertEqual(code,200,data)
        self.assertEqual(self.api('/api/workbench')[1]['projects'][0]['path'],str(self.root.resolve()))
        self.assertEqual(self.api('/api/workbench',user='developer')[1]['projects'],[])

    def test_jsonl_session_and_goal_policy(self):
        sid='0199a213-81c0-7800-8aa1-bbab2a035a53'
        self.assertEqual(detect_session_id(json.dumps({'type':'thread.started','thread_id':sid})),sid)
        task=self.task(goal='完成检查',auto_restart=True,auto_continue_goal=True,start_immediately=False,launch_mode='draft',max_restart_attempts=3)
        stored=self.control.store.get_task(task['id'])
        self.assertIn('/goal 完成检查',self.control.manager.execution_prompt(stored))
        self.assertEqual(stored.metadata['resume_command'],'/goal resume')
        self.control.store.transition_task(task['id'],'running')
        waiting=self.control.manager._mark_waiting_recovery(task['id'],'HTTP 429',http_status=429)
        self.assertEqual(waiting.status,'waiting_recovery')
        self.assertEqual(waiting.metadata['resume_command'],'/goal resume')
        code,data=self.api(f"/api/tasks/{task['id']}/control",{'auto_continue_goal':False,'auto_restart':False},'PATCH')
        self.assertEqual(code,200,data);self.assertFalse(data['task']['metadata']['auto_restart'])

    def test_scheduled_start_and_deadline_with_no_browser(self):
        now=time.time();task=self.task(start_at=now+120,run_for_seconds=5)
        self.assertEqual(task['status'],'pending')
        self.control.manager.start_task(task['id']);self.assertEqual(self.control.store.get_task(task['id']).status,'pending')
        # Persist and reload the scheduled record before reaching the deadline.
        self.control.store.flush()
        from app.state import TaskStore
        self.assertEqual(TaskStore(self.root/'tasks.json').get_task(task['id']).metadata['start_at'],now+120)
        with patch('app.runner.time.time',return_value=now+121):self.control._schedule_tick(now+121)
        live=self.control.store.get_task(task['id']);self.assertEqual(live.status,'running')
        deadline=live.metadata['runtime']['deadline_at'];self.assertEqual(deadline,now+126)
        self.control._schedule_tick(deadline+1)
        stopped=self.control.store.get_task(task['id']);self.assertEqual(stopped.status,'canceled')
        self.assertEqual(stopped.metadata['runtime']['cancel_reason'],'schedule_deadline')
        self.assertFalse(self.control.manager._processes[task['id']].poll() is None)
        self.control._schedule_tick(deadline+100);self.assertEqual(self.control.store.get_task(task['id']).status,'canceled')

    def test_draft_does_not_auto_start_and_stop_cancels_schedule(self):
        task=self.task(start_immediately=False,launch_mode='draft')
        self.control.manager.start_task(task['id']);self.assertEqual(self.control.store.get_task(task['id']).status,'pending')
        code,data=self.api(f"/api/tasks/{task['id']}/start",{})
        self.assertEqual(data['task']['status'],'running')
        scheduled=self.task(start_at=time.time()+100)
        self.api(f"/api/tasks/{scheduled['id']}/stop",{})
        self.control._schedule_tick(time.time()+200)
        self.assertEqual(self.control.store.get_task(scheduled['id']).status,'canceled')

    def test_followup_is_atomic_and_grouped(self):
        task=self.task()
        self.assertEqual(self.api(f"/api/tasks/{task['id']}/continue",{'prompt':'next'})[0],409)
        self.api(f"/api/tasks/{task['id']}/stop",{})
        # Fake only launch command, still spawn a real local process for next turn.
        self.control.settings.default_command=shlex.join([sys.executable,'-c','import time; time.sleep(20)'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:self.api(f"/api/tasks/{task['id']}/continue",{'prompt':'next'}),range(2)))
        self.assertEqual(sorted(code for code,_ in results),[200,409])
        group=self.api('/api/workbench')[1]['projects'][0]['conversations'][0]
        self.assertEqual(group['turns'],2)
        self.assertEqual(len(self.api(f"/api/tasks/{group['task']['id']}/conversation")[1]['turns']),2)
        self.assertEqual(self.api(f"/api/tasks/{task['id']}/control",{'goal':'x'},'PATCH',user='developer')[0],403)

    def test_invalid_schedules_and_policy(self):
        for data in [{'start_at':float('nan')},{'run_for_seconds':-2},{'start_at':100,'stop_at':50},{'auto_continue_goal':'true'},{'auto_restart':'false'}]:
            with self.assertRaises(ValueError):control_policy(data)

    def test_goal_defaults_and_explicit_command_without_separate_objective(self):
        base = {'title': 'Goal draft', 'prompt': '检查项目', 'start_immediately': False,
                'launch_mode': 'draft', 'workspace': {'project_dir': str(self.root)}}
        for fields, expected in [
            ({}, True),
            ({'auto_continue_goal': False}, False),
            ({'auto_continue_goal': False, 'auto_restart': False, 'prompt': '/goal 检查项目'}, True),
        ]:
            with self.subTest(fields=fields):
                status, response = self.api('/api/tasks', {**base, **fields})
                self.assertEqual(status, 200, response)
                task = self.control.store.get_task(response['task']['id'])
                self.assertEqual(task.metadata['auto_continue_goal'], expected)
                self.assertEqual(task.prompt, fields.get('prompt', base['prompt']))
                self.assertEqual(self.control.manager.execution_prompt(task), '/goal 检查项目' if expected else '检查项目')
                self.assertEqual(task.metadata['resume_command'], '/goal resume' if expected else '/resume')
                if expected:
                    self.assertTrue(task.metadata['auto_restart'])

    def test_project_aliases_are_one_project(self):
        from app.platform_compat import project_identity
        alias = self.root/'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        task = self.task(start_immediately=False, launch_mode='draft')
        projects = build_workbench([task], [{'path':str(alias),'name':'Project'}])
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]['path'], project_identity(str(self.root)))
        self.assertEqual(len(projects[0]['conversations']), 1)

    def test_goal_rounds_do_not_exhaust_error_retries_and_beast_respects_delay(self):
        task = self.task(start_immediately=False, goal='keep working', auto_restart=True,
                         auto_continue_goal=True, max_restart_attempts=1, workbench=True)
        def launch(record):
            return self.control.store.transition_task(record.id, 'running')
        with patch.object(self.control.manager, '_start_local', side_effect=launch):
            for _ in range(4):
                self.control.store.transition_task(task['id'], 'running')
                self.control.manager._mark_goal_continuation(task['id'], 'fixture goal round', exit_code=0)
                self.control.store.patch_task(task['id'], metadata={'runtime':{'next_retry_at':0}})
                self.assertEqual(len(self.control._recover_waiting_project_window(1,set())), 1)
            live = self.control.store.get_task(task['id'])
            self.assertEqual(live.metadata['runtime']['error_retry_count'], 0)
            self.control.manager._mark_waiting_recovery(task['id'], 'HTTP 429', http_status=429, retry_after_seconds=60)
            self.control.ui_settings['recovery_beast_mode'] = True
            self.assertEqual(self.control._recover_waiting_project_window(1,set()), [])
            self.assertEqual(self.control.manager.recover_waiting_tasks(ignore_delay=True), [])
            self.control.store.patch_task(task['id'], metadata={'runtime':{'next_retry_at':0}})
            self.assertEqual(len(self.control._recover_waiting_project_window(1,set())), 1)
            self.assertEqual(live.metadata['runtime']['error_retry_count'], 1)
            exhausted = self.control.manager._mark_waiting_recovery(task['id'], 'HTTP 429', http_status=429)
            self.assertEqual(exhausted.status, 'failed')

    def test_pending_model_rebuilds_command_and_deadline_edit_keeps_origin(self):
        # Configuration only: the Codex command is never launched.
        draft = self.task(command='codex exec', managed=True, start_immediately=False, launch_mode='draft')
        code, data = self.api(f"/api/tasks/{draft['id']}/control", {'model':'gpt-5.6-sol','reasoning_effort':'medium'}, 'PATCH')
        self.assertEqual(code, 200, data)
        metadata = data['task']['metadata']
        self.assertEqual(metadata['model'], 'gpt-5.6-sol')
        self.assertIn('--model gpt-5.6-sol', metadata['command'])
        self.assertNotIn('model_reasoning_effort=', metadata['command'])
        self.assertIn('--yolo', metadata['command'])
        task = self.task(run_for_seconds=60)
        origin = task['metadata']['runtime']['first_started_at']
        code, data = self.api(f"/api/tasks/{task['id']}/control", {'run_for_seconds':120}, 'PATCH')
        self.assertEqual(code, 200, data)
        self.assertEqual(data['task']['metadata']['runtime']['deadline_at'], origin+120)
        self.assertEqual(self.api(f"/api/tasks/{task['id']}/control", {'model':'changed'}, 'PATCH')[0], 400)
        self.api(f"/api/tasks/{task['id']}/stop", {})
        self.control.settings.default_command = shlex.join([sys.executable,'-c','print("fixture")'])
        code, data = self.api(f"/api/tasks/{task['id']}/continue", {'prompt':'later','start_at':time.time()+60})
        self.assertEqual(code, 200, data)
        self.assertEqual(data['task']['status'], 'pending')
        self.assertEqual(data['task']['metadata']['run_for_seconds'], 120)
        self.assertNotIn('deadline_at', data['task']['metadata'].get('runtime', {}))

    def test_optional_plugin_and_tool_output_cannot_trigger_recovery(self):
        from app.session_policy import detect_http_status, detect_recoverable_error, detect_completion_signal
        for text in ['2026-09-20 WARN codex_core_plugins::manager: featured plugin status 401 Unauthorized', json.dumps({'type':'item.completed','item':{'type':'command_execution','aggregated_output':'HTTP 429 task complete'}})]:
            self.assertIsNone(detect_http_status(text))
            self.assertIsNone(detect_recoverable_error(text))
            self.assertFalse(detect_completion_signal(text))
        self.assertEqual(detect_http_status(json.dumps({'type':'error','message':'HTTP 429 Too Many Requests'})),429)

    def test_archive_move_delete_and_restore(self):
        task=self.task()
        endpoint=f"/api/tasks/{task['id']}/organize"
        self.assertEqual(self.api(endpoint,{'archived':True},'PATCH')[0],409)
        self.api(f"/api/tasks/{task['id']}/stop",{})
        target=self.root/'新项目'
        self.assertEqual(self.api('/api/projects',{'path':str(target),'create':True})[0],200)
        self.assertTrue(target.is_dir())
        self.assertEqual(self.api(endpoint,{'project':str(target.resolve()),'title':'renamed'},'PATCH')[0],200)
        catalog=self.api('/api/workbench')[1]
        self.assertTrue(self.api('/api/workbench?revision='+catalog['revision'])[1]['unchanged'])
        groups=[g for p in catalog['projects'] for g in p['conversations']]
        self.assertEqual(groups[0]['title'],'renamed')
        self.assertEqual(self.api(endpoint,{'archived':True},'PATCH')[0],200)
        self.assertFalse(any(p['conversations'] for p in self.api('/api/workbench')[1]['projects']))
        self.assertTrue(any(p['conversations'] for p in self.api('/api/workbench?scope=archived')[1]['projects']))
        self.assertEqual(self.api(f"/api/tasks/{task['id']}/continue",{'prompt':'next'})[0],409)
        self.assertEqual(self.api(endpoint,{},'DELETE')[0],200)
        self.assertTrue(any(p['conversations'] for p in self.api('/api/workbench?scope=deleted')[1]['projects']))
        self.assertEqual(self.api(endpoint,{'restore':True},'PATCH')[0],200)
        self.assertTrue(any(p['conversations'] for p in self.api('/api/workbench')[1]['projects']))

    def test_edit_pending_prompt_and_next_turn_model(self):
        task=self.task(start_immediately=False,launch_mode='draft')
        path=f"/api/tasks/{task['id']}/prompt"
        self.assertEqual(self.api(path,{'prompt':'updated prompt'},'PATCH')[1]['task']['prompt'],'updated prompt')
        self.api(f"/api/tasks/{task['id']}/stop",{})
        self.assertEqual(self.api(path,{'prompt':'overwrite history'},'PATCH')[0],409)
        self.control.settings.default_command=shlex.join([sys.executable,'-c','print("done")'])
        code,data=self.api(f"/api/tasks/{task['id']}/continue",{'prompt':'next','model':'test-model','reasoning_effort':'low'})
        self.assertEqual(code,200,data)
        self.assertEqual(data['task']['metadata']['model'],'test-model')
        self.assertEqual(data['task']['metadata']['reasoning_effort'],'low')

    def test_429_restarts_same_fake_cli_session_with_goal_resume(self):
        # This executable is a local fixture, never the real Codex binary.
        bin_dir=self.root/'bin';bin_dir.mkdir()
        executable=bin_dir/'codex'
        received=self.root/'received.json'
        session='0199a213-81c0-7800-8aa1-bbab2a035a53'
        executable.write_text('#!'+sys.executable+'\n'+f'''import sys,json,pathlib
prompt=sys.stdin.read()
print(json.dumps({{'type':'thread.started','thread_id':{session!r}}}),flush=True)
if 'resume' in sys.argv:
 pathlib.Path({str(received)!r}).write_text(json.dumps({{'argv':sys.argv,'prompt':prompt}}))
 print(json.dumps({{'type':'item.completed','item':{{'type':'agent_message','text':'task complete'}}}}),flush=True)
else:
 print(json.dumps({{'type':'error','message':'HTTP 429 Too Many Requests'}}),flush=True)
''')
        executable.chmod(0o755)
        import os
        task=self.task(command='codex exec --json',network={'env':{'PATH':str(bin_dir)+os.pathsep+os.environ.get('PATH','')}},goal='完成模拟目标',auto_restart=True,auto_continue_goal=True,recover_delay_seconds=0,workbench=True,max_restart_attempts=3)
        deadline=time.time()+4
        while self.control.store.get_task(task['id']).status!='waiting_recovery' and time.time()<deadline:time.sleep(.02)
        self.assertEqual(self.control.store.get_task(task['id']).status,'waiting_recovery')
        self.control.manager.recover_waiting_tasks()
        deadline=time.time()+4
        while self.control.store.get_task(task['id']).status!='succeeded' and time.time()<deadline:time.sleep(.02)
        self.assertEqual(self.control.store.get_task(task['id']).status,'succeeded')
        payload=json.loads(received.read_text())
        self.assertIn(session,payload['argv']);self.assertNotIn('--last',payload['argv'])
        self.assertIn('/goal resume',payload['prompt']);self.assertIn('/goal edit 完成模拟目标',payload['prompt'])

    def test_codex_history_and_storage_admin_routes(self):
        from app.codex_history import CodexHistory
        from tests.test_codex_history import fixture
        home=self.root/'history-source';fixture(home)
        self.control.codex_history=CodexHistory(self.control.platform_db,home)
        self.assertEqual(self.api('/api/codex-history/sync',{},user='developer')[0],403)
        self.assertEqual(self.api('/api/storage',user='developer')[0],403)
        self.assertEqual(self.api('/api/codex-history/sync',{})[1]['threads'],2)
        self.assertEqual(len(self.control.store.project_tasks()),0)
        catalog=self.api('/api/workbench')[1]
        self.assertTrue(self.api('/api/workbench?revision='+catalog['revision'])[1]['unchanged'])
        groups=[g for p in catalog['projects'] for g in p['conversations']]
        self.assertEqual(len(groups),1);self.assertEqual(groups[0]['task']['status'],'history')
        self.assertEqual(self.api('/api/workbench',user='developer')[1]['projects'],[])
        self.assertEqual(self.api('/api/codex-history/codex:root/page')[0],200)
        self.assertEqual(self.api('/api/codex-history/codex:root/page',user='developer')[0],403)
        self.assertEqual(self.api('/api/tasks/codex:root/start',{})[0],404)
        self.api('/api/codex-history/codex:root/organize',{'delete':True},'PATCH')
        self.api('/api/codex-history/sync',{})
        deleted=[g for p in self.api('/api/workbench?scope=deleted')[1]['projects'] for g in p['conversations']]
        self.assertEqual(len(deleted),1)
        self.api('/api/codex-history/codex:root/organize',{'restore':True},'PATCH')
        self.assertEqual(self.api('/api/storage/scan',{'path':'/etc'})[0],400)
        result=self.api('/api/storage/scan',{'path':str(home)})[1]
        self.assertGreater(result['bytes'],0);self.assertEqual(result['candidates'],[])
