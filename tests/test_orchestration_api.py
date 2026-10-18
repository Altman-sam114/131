"""v2 HTTP integration, real local fake CLI process; zero model/provider calls."""
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from app.config import Settings
from app.server import create_server
from app.orchestration.runner import SimulatorRunner
from app.orchestration_runner import TaskManagerRunner


class WorkflowAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='workflow-http-');self.root=Path(self.tmp.name).resolve()
        root=self.root
        class TestSettings(Settings):
            @property
            def data_dir(self):return root
            @property
            def tasks_file(self):return root/'tasks.json'
            @property
            def settings_file(self):return root/'settings.json'
        (root/'settings.json').write_text(json.dumps({'throughput_scheduler_enabled':False,'api_key_monitor_enabled':False,'auto_recover_enabled':False,'use_external_codex_config':False,'local_docker_mode':False}))
        self.server=create_server(TestSettings(mode='simulator',host='127.0.0.1',port=0,workspace_root=root,local_folder_roots=[root],docker_mode_enabled=False,auto_restart_enabled=False,session_health_interval_seconds=60))
        self.control=self.server.control;self.control._scheduler_stop.set()
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.base=f'http://127.0.0.1:{self.server.server_port}'
        self.workspace=self.root/'project';self.workspace.mkdir()
        self.project=self.api('/projects',{'name':'HTTP fixture','workspace':str(self.workspace),'canonical_workspace':str(self.workspace),'policy':{'continuation_delay':0}})[1]['project']
        self.pid=self.project['id']

    def tearDown(self):
        self.control._scheduler_stop.set();self.control._throughput_stop.set();self.control.manager._session_health_stop.set()
        for task in self.control.store.project_tasks():
            if task['status'] in {'running','queued','pending','waiting_recovery'}:self.control.manager.stop_task(task['id'])
        self.control.workflow.close();self.server.shutdown();self.server.server_close();self.thread.join();self.control.store.flush();self.tmp.cleanup()

    def api(self,path,body=None,method=None,user='admin',key=''):
        req=Request(self.base+'/api/v2'+path,data=json.dumps(body).encode() if body is not None else None,method=method or ('POST' if body is not None else 'GET'),headers={'Content-Type':'application/json','X-Codex-User':user,'Idempotency-Key':key})
        try:
            with urlopen(req,timeout=5) as response:return response.status,json.load(response)
        except HTTPError as error:return error.code,json.load(error)

    def task(self,title='A',**extra):
        status,response=self.api('/projects/'+self.pid+'/tasks',{'title':title,'objective':'fixture only','acceptance':[{'id':'review','description':'fixture result'}],'review_policy':'manual',**extra})
        self.assertEqual(status,200,response);return response['task']

    def test_http_acl_idempotency_revisions_and_compact_project_list(self):
        a=self.task();p=self.api('/projects/'+self.pid)[1]['project']
        body={'name':'rename','expected_revision':p['revision']}
        first=self.api('/projects/'+self.pid,body,'PATCH',key='edit')
        self.assertEqual(self.api('/projects/'+self.pid,body,'PATCH',key='edit'),first)
        self.assertEqual(self.api('/projects/'+self.pid,body,'PATCH')[0],409)
        self.assertEqual(self.api('/projects/'+self.pid,user='developer')[0],403)
        self.assertEqual(self.api('/events',user='developer')[1]['events'],[])
        self.assertNotIn('tasks',self.api('/projects')[1]['projects'][0])
        self.assertEqual(self.api('/tasks/'+a['id']+'/artifacts?ref=/etc/passwd')[0],403)

    def test_browser_payload_review_task_actions_and_schedule(self):
        a=self.task();b=self.task('B')
        self.control.workflow.runner=SimulatorRunner([{'outcome':'complete','ticks':0}])
        self.assertEqual(self.api('/projects/'+self.pid+'/actions',{'action':'start'})[0],200)
        self.control.workflow.tick();self.control.workflow.tick()
        run=self.api('/tasks/'+a['id']+'/runs')[1]['runs'][0]
        self.assertEqual(self.api('/tasks/'+a['id']+'/review',{'decision':'approve','task_revision':1,'run_id':run['id']})[1]['task']['status'],'done')
        self.assertEqual(self.api('/tasks/'+b['id'],{'action':'cancel','expected_revision':1},'PATCH')[1]['task']['status'],'canceled')
        body={'enabled':True,'timezone':'Asia/Taipei','expected_revision':0,'rule':{'kind':'interval','anchor_at':time.time()+60,'interval_seconds':18000,'window_duration_seconds':1800}}
        status,data=self.api('/projects/'+self.pid+'/schedule',body,'PATCH',key='schedule')
        self.assertEqual(status,200,data);self.assertEqual(data['schedule']['rule']['window_duration'],1800)
        self.assertEqual(len(data['schedule']['preview']),5)
        self.assertEqual(self.api('/projects/'+self.pid+'/schedule',body,'PATCH',key='schedule'),(status,data))

    def test_dynamic_catalog_fixture_and_task_model_override(self):
        a=self.task(model_ref={'model_id':'fixture/gemini','effort':'low'},review_policy='self_report')
        self.control.workflow.runner=SimulatorRunner([{'outcome':'complete','ticks':0}])
        status,catalog=self.api('/execution-contexts/current/models?project_id='+self.pid)
        self.assertEqual(status,200);self.assertEqual(catalog['source'],'simulator_fixture')
        self.api('/projects/'+self.pid+'/actions',{'action':'start'});self.control.workflow.tick()
        launch=self.control.workflow.runner.launches[0]
        self.assertEqual(launch['model'],'route/gemini-fixture');self.assertEqual(launch['effort'],'low')
        self.assertEqual(launch['config_snapshot']['model_id'],'fixture/gemini')
        self.control.workflow.tick();self.assertEqual(self.api('/projects/'+self.pid)[1]['project']['status'],'done')

    def test_missing_model_stops_and_manual_model_requires_explicit_selection(self):
        a=self.task(model_ref={'model_id':'gone'},review_policy='self_report')
        self.api('/projects/'+self.pid+'/actions',{'action':'start'});self.control.workflow.tick()
        p=self.api('/projects/'+self.pid)[1]['project']
        self.assertEqual(p['status'],'needs_configuration');self.assertEqual(len(self.control.workflow.runner.launches),0)
        self.api('/tasks/'+a['id'],{'model_ref':{'model_id':'custom-unverified','manual':True}},'PATCH')
        self.control.workflow.tick();self.assertEqual(self.control.workflow.runner.launches[0]['model'],'custom-unverified')

    def test_local_fake_cli_argv_result_and_exact_session_bridge(self):
        cli=self.root/'codex';fixture=Path(__file__).parent/'fixtures/fake_workflow_cli.py'
        cli.write_text('#!'+sys.executable+'\n'+fixture.read_text());cli.chmod(0o755)
        self.control.settings.mode='local';self.control.settings.default_command=shlex.join([str(cli),'exec','--full-auto'])
        self.control.ui_settings['default_command']=self.control.settings.default_command
        self.control.catalog.discoverer=lambda context:{'source':'fake model/list','models':[{'id':'picker','model':'route/custom','isDefault':True,'supportedReasoningEfforts':[{'reasoningEffort':'high'}]}]}
        self.control.workflow.runner=TaskManagerRunner(self.control)
        a=self.task(model_ref={'model_id':'picker','effort':'high'},review_policy='self_report');self.task('B',review_policy='self_report')
        self.api('/projects/'+self.pid+'/actions',{'action':'start'})
        expires=time.monotonic()+6
        while time.monotonic()<expires:
            self.control.workflow.tick()
            if self.api('/projects/'+self.pid)[1]['project']['status']=='done':break
            time.sleep(.02)
        self.assertEqual(self.api('/projects/'+self.pid)[1]['project']['status'],'done')
        capture=[json.loads(line) for line in (self.workspace/'fake-cli-capture.jsonl').read_text().splitlines()]
        self.assertEqual(len(capture),2)
        self.assertIn('route/custom',capture[0]['argv']);self.assertNotIn('picker',capture[0]['argv'])
        self.assertIn('model_reasoning_effort="high"',capture[0]['argv'])
        runs=self.api('/tasks/'+a['id']+'/runs')[1]['runs']
        self.assertEqual(runs[0]['session_id'],'fixture-opaque-'+a['id'])
        self.assertEqual(runs[0]['receipt']['exit_code'],0)
        self.assertTrue(all(not t['metadata']['auto_restart'] for t in self.control.store.project_tasks()))
        self.assertEqual(self.api('/tasks/'+a['id']+'/artifacts?run_id='+runs[0]['id']+'&ref=handoff')[0],200)

    def test_migration_preserves_sources_schedule_backup_and_deduplicates(self):
        plan=self.control.automations.save('admin',{'title':'legacy','prompt':'fixture goal','project_dir':str(self.workspace),'start_at':time.time()+60,'kind':'interval','interval_hours':5,'run_for_seconds':1200})
        status,response=self.api('/migration/apply',{'items':[{'automation_id':plan['id']}]},key='migrate')
        self.assertEqual(status,200,response)
        project=response['projects'][0]
        self.assertFalse(project['enabled']);self.assertEqual(project['schedule']['rule']['window_duration'],1200)
        self.assertEqual(project['tasks'][0]['status'],'ready');self.assertEqual(project['tasks'][0]['review_policy'],'manual')
        self.assertFalse(self.control.automations.get('admin',plan['id'])['enabled'])
        self.assertTrue((Path(response['backup']['path'])/'manifest.json').exists())
        again=self.api('/migration/apply',{'items':[{'automation_id':plan['id']}]},key='migrate')
        self.assertEqual(again[0],200,again);self.assertEqual(len(again[1]['projects'][0]['tasks']),1)
        self.assertEqual(self.api('/migration/apply',{'items':[{}]})[0],400)

    def test_registered_directory_has_one_controller(self):
        legacy=self.control.manager.create_task_record({'title':'legacy','prompt':'fixture','command':'fixture','managed':False,'workspace':{'project_dir':str(self.workspace)}})
        from app.orchestration.models import WorkflowError
        with self.assertRaises(WorkflowError):self.control.manager.start_task(legacy.id)
        plan=self.control.automations.save('admin',{'title':'active','prompt':'fixture','project_dir':str(self.workspace),'start_at':time.time()+60})
        # A durable legacy execution still owned by its original controller blocks migration.
        self.control.store.transition_task(legacy.id,'running')
        self.assertEqual(self.api('/migration/apply',{'items':[{'automation_id':plan['id']}]})[0],409)
        self.assertTrue(self.control.automations.get('admin',plan['id'])['enabled'])


    def test_large_queue_paginates_and_calendar_uses_server_rules(self):
        for i in range(205):self.task(str(i))
        first=self.api('/projects/'+self.pid)[1]['project']
        second=self.api('/projects/'+self.pid+'?offset=200')[1]['project']
        self.assertEqual(len(first['tasks']),200);self.assertEqual(len(second['tasks']),5)
        self.assertEqual(second['task_total'],205);self.assertEqual(len(second['movable_task_ids']),205)
        self.assertNotIn('tasks',self.api('/projects')[1]['projects'][0])
        anchor=time.time()+60
        status,data=self.api('/projects/'+self.pid+'/schedule',{'timezone':'Asia/Taipei','enabled':True,'rule':{'kind':'daily','anchor_at':anchor,'window_duration':1800}},'PATCH')
        self.assertEqual(status,200,data)
        windows=self.api('/projects/'+self.pid+'/schedule?after='+str(anchor)+'&before='+str(anchor+3*86400))[1]['windows']
        self.assertEqual(len(windows),3);self.assertEqual(windows[1]['start_at']-windows[0]['start_at'],86400)


    def test_worker_discovery_runs_on_execution_side_and_reports_real_context(self):
        from app.mac_worker_service import WorkerRegistry
        from unittest.mock import patch
        registry=WorkerRegistry(mock=True,allowed_roots=[self.root])
        self.control.settings.mode='local-mac'
        with patch.object(self.control.manager._mac_worker,'models',side_effect=registry.models) as remote, patch('app.codex_adapter.catalog.subprocess.Popen') as spawn:
            status,data=self.api('/execution-contexts/current/models?project_id='+self.pid)
        self.assertEqual(status,200,data);self.assertEqual(data['source'],'worker/simulator_fixture')
        self.assertEqual(data['execution_context']['cwd'],str(self.workspace))
        self.assertEqual(remote.call_count,1);spawn.assert_not_called()
        self.assertEqual(registry.tasks,{})

    def test_worker_catalog_uses_fake_rpc_not_any_session(self):
        from app.mac_worker_service import WorkerRegistry
        home=self.root/'worker-home';home.mkdir()
        fixture=self.root/'catalog.json';capture=self.root/'rpc.jsonl'
        fixture.write_text(json.dumps({'pages':[[{'id':'worker-model','model':'worker/route','isDefault':True}]]}))
        executable=self.root/'codex';executable.write_text('#!'+sys.executable+'\n'+(Path(__file__).parent/'fixtures/fake_catalog_cli.py').read_text());executable.chmod(0o755)
        registry=WorkerRegistry(allowed_roots=[self.root])
        data=registry.models({'cwd':str(self.workspace),'binary':str(executable),'codex_home':str(home),'env':{'FAKE_CATALOG_FIXTURE':str(fixture),'FAKE_CATALOG_CAPTURE':str(capture)}})
        self.assertTrue(data['available']);self.assertEqual(data['models'][0]['model'],'worker/route')
        records=[json.loads(line) for line in capture.read_text().splitlines()]
        self.assertEqual([r['method'] for r in records if r['event']=='rpc'],['initialize','initialized','model/list'])
        self.assertEqual(registry.tasks,{})


if __name__=='__main__':unittest.main()
