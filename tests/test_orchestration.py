"""Workflow state-machine/fault tests: deterministic simulator, temporary SQLite/files."""
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.orchestration import ProjectOrchestrator
from app.orchestration.models import WorkflowError
from app.orchestration.policy import allowed_window, next_eligible, normalize_policy, normalize_schedule
from app.orchestration.results import atomic_write, validate_result, verify_acceptance
from app.orchestration.runner import SimulatorRunner
from app.orchestration.store import WorkflowStore, decode


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='workflow-fixture-')
        self.root = Path(self.tmp.name).resolve()
        self.now = 100000.
        self.runner = SimulatorRunner()
        self.service = ProjectOrchestrator(self.root/'platform.db', self.runner, clock=lambda: self.now, max_concurrent=1)
        self.workspace = self.root/'project'; self.workspace.mkdir()
        (self.workspace/'proof.json').write_text('{"passed":true}')
        self.project = self.service.create_project('alice', {'name':'fixture', 'canonical_workspace':str(self.workspace), 'mode':'queue', 'policy':{'continuation_delay':0}})
        self.pid = self.project['id']
        self.checks = [{'id':'proof','kind':'json','path':'proof.json','equals':{'passed':True}}]

    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def task(self, title='A', **extra):
        return self.service.create_task('alice', self.pid, {'title':title,'objective':'Only fixture work '+title,'acceptance':self.checks, **extra})

    def start(self, scripts):
        self.runner.scripts.extend({'ticks':0, **s} for s in scripts)
        self.service.project_action('alice', self.pid, 'start')
        self.service.tick()

    def current(self):
        return self.service.get_project('alice', self.pid)

    def step(self, seconds=0):
        self.now += seconds; self.service.tick()

    def test_three_incomplete_turns_then_exactly_one_successor(self):
        a=self.task(); b=self.task('B')
        self.start([{'outcome':'incomplete','summary':str(i)} for i in range(3)]+[{'outcome':'complete'},{'outcome':'complete'}])
        for _ in range(3):
            self.step();self.assertEqual(self.runner.launches[-1]['task_id'],a['id'])
            self.assertEqual(len(self.service.list_runs('alice',b['id'])),0)
        self.step();self.assertEqual(self.runner.launches[-1]['task_id'],b['id'])
        runs=self.service.list_runs('alice',a['id']);self.assertEqual(len(runs),4)
        self.assertEqual(len({r['nonce'] for r in runs}),4)
        self.assertEqual(len({r['session_id'] for r in runs}),4)
        self.assertFalse(self.service._settle(runs[0]['id'], {'stopped':True,'exit_code':0}, self.now))
        self.step();self.assertEqual(self.current()['status'],'done')
        self.assertEqual(len(self.runner.launches),5)
        self.assertEqual(sum(e['type']=='task.completed' for e in self.service.events('alice')['events']),2)

    def test_invalid_result_variants_never_advance(self):
        a=self.task();self.task('B')
        self.start([{'outcome':'complete','result_patch':{'run_nonce':'old'}}])
        self.step();self.assertEqual(self.service.get_task('alice',a['id'])['status'],'ready')
        run=self.service.list_runs('alice',a['id'])[0]
        candidate=json.loads(Path(run['request']['result_path']).read_text())
        candidate['run_nonce']=run['nonce']
        variants=[{'run_id':'old'}, {'task_revision':True}, {'task_id':'other'}, {'project_id':'other'}, {'schema_version':2}, {'handoff_path':'../outside'}, {'checks':[]}, {'checks':[{'criterion_id':'wrong','claimed_status':'passed','evidence':''}]}, {'outcome':'DONE'}, {'extra':1}]
        for change in variants:
            with self.subTest(change=change),self.assertRaises(WorkflowError):
                validate_result(run, a, str(self.workspace), {**candidate,**change})
        path=Path(run['request']['result_path'])
        for raw in ('{"outcome":', '{"a":1,"a":2}', 'NaN'):
            path.write_text(raw)
            with self.assertRaises(WorkflowError):validate_result(run,a,str(self.workspace))
        self.assertEqual(len(self.runner.launches),1)

    def test_missing_result_bounded_protocol_repair(self):
        a=self.task();self.task('B')
        self.start([{'missing_result':True}]*3)
        for _ in range(5):self.step(10)
        self.assertEqual(self.service.get_task('alice',a['id'])['status'],'needs_attention')
        self.assertEqual(len(self.runner.launches),3)

    def test_nonzero_exit_cannot_complete_and_auth_is_permanent(self):
        a=self.task();self.task('B')
        self.start([{'outcome':'complete','exit_code':1,'http_status':401}]);self.step()
        self.assertEqual(self.current()['status'],'needs_auth')
        self.assertEqual(self.service.get_task('alice',a['id'])['status'],'needs_auth')
        self.step(100000);self.assertEqual(len(self.runner.launches),1)

    def test_acceptance_is_independent_from_claims(self):
        a=self.task();self.task('B');(self.workspace/'proof.json').write_text('{"passed":false}')
        self.start([{'outcome':'complete'}]);self.step()
        task=self.service.get_task('alice',a['id'])
        self.assertEqual(task['normal_continuations'],1);self.assertEqual(task['failure_retries'],0)
        run=next(r for r in self.service.list_runs('alice',a['id']) if r['process_stopped'])
        self.assertFalse(run['receipt']['verification']['passed'])
        self.assertNotEqual(task['status'],'done')

    def test_manual_review_revision_and_duplicate_protection(self):
        a=self.task(review_policy='manual');b=self.task('B')
        self.start([{'outcome':'complete'}, {'outcome':'incomplete'}]);self.step()
        self.assertEqual(self.current()['status'],'waiting_review')
        run=self.service.list_runs('alice',a['id'])[0]
        body={'decision':'approve','task_revision':a['revision'],'run_id':run['id']}
        result=self.service.review_task('alice',a['id'],body,idempotency_key='review-once')
        self.assertEqual(result['status'],'done')
        self.assertEqual(self.service.review_task('alice',a['id'],body,idempotency_key='review-once'),result)
        self.step();self.assertEqual(self.runner.launches[-1]['task_id'],b['id'])
        with self.assertRaises(WorkflowError):self.service.review_task('alice',a['id'],body)

    def test_review_changes_and_skip(self):
        a=self.task(review_policy='manual');self.task('B')
        self.start([{'outcome':'complete'}, {'outcome':'complete'}]);self.step()
        run=self.service.list_runs('alice',a['id'])[0]
        self.service.review_task('alice',a['id'],{'decision':'changes_requested','run_id':run['id'],'feedback':'check fixture again'})
        self.assertEqual(self.service.get_task('alice',a['id'])['next_action'],'check fixture again')
        self.step();self.step()
        run=self.service.list_runs('alice',a['id'])[0]
        self.service.review_task('alice',a['id'],{'decision':'skip','run_id':run['id']})
        self.assertEqual(self.service.get_task('alice',a['id'])['status'],'skipped')

    def test_goal_edit_during_run_rejects_old_revision(self):
        a=self.task();self.task('B')
        self.start([{'outcome':'complete'},{'outcome':'incomplete'}])
        revised=self.service.update_task('alice',a['id'],{'objective':'changed goal','expected_revision':1})
        self.step()
        self.assertEqual(self.runner.launches[-1]['task_revision'],revised['revision'])
        self.assertIn('changed goal',self.runner.launches[-1]['prompt'])
        self.assertFalse(self.service.list_runs('alice',a['id'])[-1]['accepted'])
        self.assertEqual(self.service.list_runs('alice',a['id'])[-1]['end_reason'],'stale_revision')

    def test_long_term_milestone_waits_for_direction_and_finish_option(self):
        self.service.update_project('alice',self.pid,{'mode':'long_term'})
        a=self.task()
        self.start([{'outcome':'complete','next_action':'more declared scope'},{'outcome':'complete','next_action':''}])
        self.step();self.assertEqual(self.runner.launches[-1]['task_id'],a['id'])
        self.step();self.assertEqual(self.current()['status'],'waiting_direction')
        self.service.update_task('alice',a['id'],{'objective':'new goal','finish_on_goal':True})
        self.runner.scripts.append({'outcome':'complete','ticks':0});self.step();self.step()
        self.assertEqual(self.current()['status'],'done')

    def test_pause_survives_restart_and_unknown_stop_keeps_lease(self):
        self.task();self.start([{'stopped':False,'refuse_stop':True}])
        self.service.project_action('alice',self.pid,'pause');self.step()
        self.assertEqual(self.current()['status'],'draining')
        self.service.close();self.service=ProjectOrchestrator(self.root/'platform.db',self.runner,clock=lambda:self.now,max_concurrent=1)
        self.step(10000);self.assertEqual(len(self.runner.launches),1)
        with self.assertRaises(WorkflowError):self.service.project_action('alice',self.pid,'resume')
        with self.service.store.read() as c:self.assertEqual(c.execute('select count(*) from runner_leases').fetchone()[0],1)

    def test_pause_before_dispatch_cancels_durable_intent(self):
        self.task();self.service.project_action('alice',self.pid,'start')
        with self.service.store.transaction() as c:self.service._claim_available(c,self.now)
        self.service.project_action('alice',self.pid,'stop');self.step()
        self.assertEqual(len(self.runner.launches),0);self.assertEqual(self.current()['status'],'paused')

    def test_recover_outbox_and_lost_launch_ack_without_duplicate(self):
        a=self.task();self.service.project_action('alice',self.pid,'start')
        with self.service.store.transaction() as c:self.service._claim_available(c,self.now)
        self.service.close();self.service=ProjectOrchestrator(self.root/'platform.db',self.runner,clock=lambda:self.now)
        self.step();self.assertEqual(len(self.runner.launches),1)
        with self.service.store.transaction() as c:
            c.execute("update dispatch_outbox set state='dispatching'")
            c.execute("update execution_runs set status='starting'")
        self.service._dispatch(self.now)
        self.assertEqual(len(self.runner.launches),1)

    def test_result_written_before_settlement_and_receipt_repair(self):
        a=self.task();self.start([{'outcome':'complete'}])
        run=self.service.list_runs('alice',a['id'])[0];self.runner.inspect(run)
        self.service.close();self.service=ProjectOrchestrator(self.root/'platform.db',self.runner,clock=lambda:self.now)
        self.step();self.assertEqual(self.current()['status'],'done')
        run=self.service.list_runs('alice',a['id'])[0]
        Path(run['request']['receipt_path']).write_text('broken')
        copy=self.workspace/'.codex-orchestrator/tasks'/a['id']/'handoff.md';copy.write_text('broken')
        self.service.reconcile_handoffs()
        self.assertIn('verification',json.loads(Path(run['request']['receipt_path']).read_text()))
        self.assertNotEqual(copy.read_text(),'broken')

    def test_shared_directory_fairness_capacity_and_leases(self):
        a=self.task();self.start([{'outcome':'incomplete','summary':'A1'}])
        other=self.service.create_project('bob',{'workspace':str(self.workspace),'name':'shared'})
        self.service.create_task('bob',other['id'],{'title':'B','objective':'B','acceptance':self.checks})
        self.service.project_action('bob',other['id'],'start');self.step()
        self.assertEqual(self.runner.launches[-1]['owner'],'bob')
        self.assertEqual(self.current()['status'],'waiting_capacity')
        self.assertEqual(len(self.runner.launches),2)

    def test_provider_retry_after_and_all_quota_buckets(self):
        a=self.task();self.service.update_project('alice',self.pid,{'policy':{'mode':'resilient','failure_cooldown':3600}})
        self.start([{'exit_code':1,'failure_kind':'quota','retry_after':self.now+7200,'quota_resets':[{'blocked':True,'resetsAt':self.now+9000},{'blocked':True,'resetsAt':self.now+20000}]}])
        self.step();self.assertEqual(self.current()['next_at'],self.now+20000)
        self.step(9000);self.assertEqual(len(self.runner.launches),1)
        self.step(11000);self.assertEqual(len(self.runner.launches),2)
        task=self.service.get_task('alice',a['id']);self.assertEqual(task['quota_waits'],1);self.assertEqual(task['failure_retries'],0)

    def test_window_deadline_waits_until_old_process_stopped(self):
        self.task();self.service.update_project('alice',self.pid,{'policy':{'mode':'windowed','anchor_at':self.now,'interval_seconds':18000,'window_duration':3600}})
        self.start([{'stopped':False},{'outcome':'incomplete'}])
        self.step(3570)
        self.assertEqual(len(self.runner.launches),1)
        self.assertEqual(self.current()['next_at'],100000+18000)
        self.step(14430);self.assertEqual(len(self.runner.launches),2)

    def test_reorder_actions_acl_revision_and_idempotency(self):
        a=self.task();b=self.task('B');c=self.task('C');revision=self.current()['revision']
        order=[c['id'],a['id'],b['id']]
        first=self.service.reorder_queue('alice',self.pid,order,revision,idempotency_key='order')
        self.assertEqual(self.service.reorder_queue('alice',self.pid,order,revision,idempotency_key='order'),first)
        with self.assertRaises(WorkflowError):self.service.get_project('mallory',self.pid)
        with self.assertRaises(WorkflowError):self.service.update_task('alice',a['id'],{'objective':'stale','expected_revision':0})
        self.service.task_action('alice',c['id'],{'action':'skip','expected_revision':1})
        self.start([{'stopped':False}]);self.assertEqual(self.runner.launches[-1]['task_id'],a['id'])
        self.service.task_action('alice',b['id'],{'action':'cancel','expected_revision':1})
        self.assertEqual(self.current()['active_run']['status'],'running')
        with self.assertRaises(WorkflowError):self.service.reorder_queue('alice',self.pid,[a['id'],b['id']])

    def test_same_revision_edit_race_has_one_winner(self):
        a=self.task()
        def save(i):
            try:self.service.update_task('alice',a['id'],{'objective':str(i),'expected_revision':1});return True
            except WorkflowError:return False
        with ThreadPoolExecutor(max_workers=2) as pool:self.assertEqual(sum(pool.map(save,[1,2])),1)

    def test_two_controllers_excluded_and_schema_repeated(self):
        with self.assertRaises(WorkflowError):ProjectOrchestrator(self.root/'platform.db')
        WorkflowStore(self.root/'platform.db').migrate()
        with self.service.store.read() as c:self.assertEqual(c.execute('select max(version) from workflow_schema_migrations').fetchone()[0],2)

    def test_modes_preserve_history_and_validate_before_drain(self):
        a=self.task();b=self.task('B');self.start([{'stopped':False}])
        with self.assertRaises(WorkflowError):self.service.update_project('alice',self.pid,{'mode':'long_term'})
        self.service.update_project('alice',self.pid,{'mode':'long_term','retained_task_id':a['id']})
        self.step()
        tasks=self.service.list_tasks('alice',self.pid)
        self.assertEqual(tasks[1]['status'],'shelved');self.assertEqual(tasks[0]['kind'],'long_term')
        self.assertEqual(len(self.service.list_runs('alice',a['id'])),2) # next run starts after stop

    def test_handoff_tamper_and_symlink_rejected(self):
        a=self.task();self.start([{'outcome':'incomplete'}]);self.step()
        task=self.service.get_task('alice',a['id']);path=self.workspace/task['accepted_handoff_ref'];path.write_text('changed')
        with self.assertRaises(WorkflowError):self.service.read_artifact('alice',a['id'])
        self.service.project_action('alice',self.pid,'pause');self.step();self.service.project_action('alice',self.pid,'resume');self.step()
        self.assertEqual(self.service.get_task('alice',a['id'])['status'],'needs_attention')
        outside=self.root/'outside';outside.mkdir();link=self.workspace/'link';link.symlink_to(outside,target_is_directory=True)
        with self.assertRaises(WorkflowError):atomic_write(self.workspace,'link/handoff.md','no')
        with self.assertRaises(WorkflowError):self.service.read_artifact('alice',a['id'],reference='/etc/passwd')

    def test_no_progress_limit_and_blocked_are_distinct(self):
        a=self.task();self.start([{'outcome':'incomplete'}]*5)
        for _ in range(4):self.step()
        self.assertEqual(self.service.get_task('alice',a['id'])['status'],'needs_attention')
        self.assertEqual(len(self.runner.launches),4)

    def test_prepared_context_frozen_per_run_and_missing_model_stops(self):
        a=self.task();versions=iter([{'model':'route/one','model_id':'picker','resolved':True},WorkflowError('removed')])
        def prepare(req):
            val=next(versions)
            if isinstance(val,Exception):raise val
            return val
        self.service.prepare_context=prepare
        self.start([{'outcome':'incomplete'}]);first=self.service.list_runs('alice',a['id'])[0]
        self.assertEqual(first['config_snapshot']['model'],'route/one')
        self.step();self.assertEqual(self.current()['status'],'needs_configuration')
        self.assertEqual(len(self.runner.launches),1)

    def test_backup_includes_wal_and_preserves_source(self):
        self.task();backup=self.service.backup(self.root/'backup')
        cloned=WorkflowStore(Path(backup['directory'])/'platform.db')
        with cloned.read() as c:self.assertEqual(c.execute('select count(*) from workflow_tasks').fetchone()[0],1)
        self.assertTrue((self.root/'platform.db').exists())

    def test_health_long_tool_and_internal_retry_then_bounded_stop(self):
        a=self.task();self.start([{'stopped':False}])
        run=self.service.list_runs('alice',a['id'])[0]
        self.service._record_activity(run,{'events':[{'id':'tool1','type':'tool_started','run_id':run['id']}]},self.now)
        self.step(600);self.assertEqual(len(self.runner.stops),0)
        self.service._record_activity(run,{'events':[{'id':'tool2','type':'tool_completed'},{'id':'retry','type':'execution_error','retrying':True}]},self.now)
        self.step(1500);self.assertEqual(len(self.runner.stops),0)
        self.service._record_activity(run,{'events':[{'id':'back','type':'assistant_message'}]},self.now)
        self.step(1201);self.assertTrue(self.runner.stops)
        self.assertEqual(self.service.get_task('alice',a['id'])['failure_retries'],1)
        self.assertEqual(len(self.runner.launches),1)

    def test_late_and_duplicate_activity_is_fenced_and_log_bounded(self):
        a=self.task();self.start([{'stopped':False}]);run=self.service.list_runs('alice',a['id'])[0]
        self.service._record_activity(run,{'events':[{'id':'wrong','type':'assistant_message','run_id':'old'}]},self.now)
        self.assertIsNone(self.service.list_runs('alice',a['id'])[0]['last_work_event_at'])
        event={'id':'one','type':'assistant_message','message':'quoted DONE 429'}
        self.service._record_activity(run,{'events':[event]},self.now)
        self.service._record_activity(run,{'events':[event]},self.now+30)
        self.assertEqual(self.service.list_runs('alice',a['id'])[0]['last_work_event_at'],self.now)
        events=[{'id':str(i),'type':'diagnostic','message':'x'*30000} for i in range(25)]
        self.service._record_activity(run,{'events':events},self.now)
        data=Path(run['request']['events_path']).read_bytes();self.assertLessEqual(len(data),512*1024)
        self.assertTrue(all(isinstance(json.loads(line),dict) for line in data.splitlines()))

    def test_provider_circuit_only_one_probe_then_recovers(self):
        self.task();self.start([{'exit_code':1,'failure_kind':'network_failure'}]*3)
        for index in range(3):
            self.step()
            if index<2:self.step(3600)
        workspace=self.root/'other';workspace.mkdir()
        other=self.service.create_project('alice',{'workspace':str(workspace),'name':'other','policy':{'continuation_delay':0}})
        self.service.create_task('alice',other['id'],{'title':'other','objective':'fixture','acceptance':self.checks,'review_policy':'self_report'})
        self.service.project_action('alice',other['id'],'start')
        self.runner.scripts.append({'outcome':'complete','ticks':0})
        self.step(3600)
        with self.service.store.read() as c:
            state=c.execute('select circuit_open,probe_run_id from workflow_provider_state').fetchone()
            self.assertEqual(state[0],1);self.assertTrue(state[1])
            self.assertEqual(c.execute("select count(*) from execution_runs where process_stopped=0").fetchone()[0],1)
        self.step()
        with self.service.store.read() as c:self.assertEqual(c.execute('select circuit_open from workflow_provider_state').fetchone()[0],0)

    def test_exact_resume_and_queue_next_window(self):
        a=self.task();self.task('B')
        self.service.update_project('alice',self.pid,{'session_strategy':'resume','policy':{'mode':'windowed','anchor_at':self.now,'interval_seconds':18000,'window_duration':3600,'next_task_next_window':True}})
        self.start([{'outcome':'incomplete'},{'outcome':'complete'}])
        sid=self.service.list_runs('alice',a['id'])[0]['session_id']
        self.step();self.assertEqual(self.runner.launches[-1]['session_strategy'],'resume')
        self.assertEqual(self.runner.launches[-1]['session_id'],sid)
        self.step();self.assertEqual(len(self.runner.launches),2)
        self.step(18000);self.assertEqual(len(self.runner.launches),3)
        self.assertEqual(self.runner.launches[-1]['session_strategy'],'new')


    def test_mode_switch_and_cancel_before_launch_finalize_without_deadlock(self):
        a=self.task();b=self.task('B');self.service.project_action('alice',self.pid,'start')
        with self.service.store.transaction() as c:self.service._claim_available(c,self.now)
        self.service.update_project('alice',self.pid,{'mode':'long_term','retained_task_id':a['id']})
        self.step();self.assertEqual(self.current()['mode'],'long_term')
        self.assertEqual(self.current()['stop_intent'],'')
        self.assertEqual(len(self.runner.launches),1)

    def test_unavailable_exact_session_falls_back_to_handoff_new_session(self):
        a=self.task();self.service.update_project('alice',self.pid,{'session_strategy':'resume'})
        self.start([{'outcome':'incomplete'},{'exit_code':1,'failure_kind':'resume_unavailable'},{'outcome':'complete'}])
        self.step();self.assertEqual(self.runner.launches[-1]['session_strategy'],'resume')
        self.step();self.assertEqual(self.runner.launches[-1]['session_strategy'],'new')
        self.assertEqual(self.runner.launches[-1]['task_id'],a['id'])
        self.assertIn('最近已接受交接',self.runner.launches[-1]['prompt'])
        self.assertEqual(self.service.get_task('alice',a['id'])['failure_retries'],0)

    def test_stale_receipt_cannot_stop_a_new_generation(self):
        a=self.task();self.start([{'stopped':False}]);run=self.service.list_runs('alice',a['id'])[0]
        self.assertFalse(self.service._settle(run['id'],{'stopped':True,'exit_code':1,'controller_generation':999},self.now))
        self.assertFalse(self.service._settle(run['id'],{'stopped':True,'exit_code':1,'run_id':'old'},self.now))
        self.assertFalse(self.service.list_runs('alice',a['id'])[0]['process_stopped'])



class TimeAndVerifierTests(unittest.TestCase):
    def test_aliases_and_schedule_pause(self):
        p=normalize_policy({'mode':'resilient','failure_cooldown_seconds':7200,'continuation_delay_seconds':3})
        self.assertEqual(p['failure_cooldown'],7200);self.assertEqual(p['continuation_delay'],3)
        spec=normalize_schedule({'rule':{'anchor_at':100,'interval_seconds':300,'window_duration_seconds':60}})
        self.assertEqual(allowed_window(spec['rule'],200),(400,460))
        spec['enabled']=False
        self.assertEqual(next_eligible({'policy':normalize_policy({'mode':'windowed'})},spec,200)[2],'schedule_paused')

    def test_dst_gap_fold_cross_midnight_and_missed_window(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        tz=ZoneInfo('America/New_York')
        anchor=datetime(2026,3,7,2,30,tzinfo=tz).timestamp()
        rule=normalize_schedule({'timezone':str(tz),'rule':{'kind':'daily','anchor_at':anchor,'window_duration':3600}})['rule']
        at,_=allowed_window(rule,datetime(2026,3,8,0,tzinfo=tz).timestamp())
        self.assertEqual(datetime.fromtimestamp(at,tz).day,9)
        anchor=datetime(2026,10,31,1,30,tzinfo=tz).timestamp();rule['anchor_at']=anchor
        at,_=allowed_window(rule,datetime(2026,11,1,0,tzinfo=tz).timestamp())
        self.assertEqual(datetime.fromtimestamp(at,tz).fold,0)
        self.assertEqual(allowed_window({'kind':'interval','anchor_at':100,'interval_seconds':300,'window_duration':200},250),(250,300))
        self.assertEqual(allowed_window({'kind':'interval','anchor_at':100,'interval_seconds':300,'window_duration':200,'missed_policy':'skip'},250),(400,600))

    def test_unknown_quota_reset_retries_after_policy_instead_of_deadlock(self):
        project={'policy':normalize_policy(), 'next_run_at':4600}
        at,_,reason=next_eligible(project,None,1000,{'retry_after':4600,'quota':[{'blocked':True,'resets_at':None}]})
        self.assertEqual(at,4600);self.assertEqual(reason,'quota_unknown')

    def test_skip_missed_window_still_allows_in_window_continuation(self):
        spec=normalize_schedule({'enabled':True,'rule':{'kind':'interval','anchor_at':1000,'interval_seconds':1000,'window_duration':900,'missed_policy':'skip'}})
        project={'policy':normalize_policy(), 'last_dispatched_at':1002}
        self.assertEqual(next_eligible(project,spec,1500)[0],1500)
        project['last_dispatched_at']=0
        self.assertEqual(next_eligible(project,spec,1500)[0],2000)

    def test_deterministic_command_pass_failure_timeout_and_output_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            def check(program, **kwargs):
                return verify_acceptance({'acceptance':[{'id':'cmd','kind':'command','argv':[sys.executable,'-c',program],**kwargs}]},tmp)
            self.assertTrue(check('print("fixture")')['passed'])
            self.assertFalse(check('raise SystemExit(2)')['passed'])
            self.assertFalse(check('import time;time.sleep(10)',timeout=.05)['passed'])
            self.assertFalse(check('print("x"*100000)')['passed'])

if __name__=='__main__':unittest.main()
