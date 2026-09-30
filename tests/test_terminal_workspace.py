import base64
import os
import shlex
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from app.terminal_runtime import TerminalHub, spawn_pty, drain_pty
from app.database import PlatformDatabase


class TerminalTests(unittest.TestCase):
    def test_raw_byte_cursor_bounds_and_epoch(self):
        hub = TerminalHub(per_task=8, total=12)
        hub.begin('a', pid=123)
        hub.append('a', b'\x1b[31mred')
        first = hub.read('a')
        self.assertEqual(base64.b64decode(first['data']), b'\x1b[31mred')
        self.assertEqual(base64.b64decode(hub.read('a', first['cursor'], first['epoch'])['data']), b'')
        hub.append('a', b'123456789')
        self.assertTrue(hub.read('a', 0)['gap'])
        self.assertEqual(base64.b64decode(hub.read('a')['data']), b'23456789')
        hub.begin('b'); hub.append('b', b'abcdefgh')
        self.assertLessEqual(sum(len(c['data']) for c in hub._channels.values()),12)
        hub.begin('a'); self.assertTrue(hub.read('a',first['cursor'],first['epoch'])['reset'])

    @unittest.skipIf(os.name == 'nt', 'POSIX PTY')
    def test_real_pty_tty_and_no_newline_bytes(self):
        program = "import os,sys;sys.stdout.write('TTY='+str(os.isatty(1))+'\\x1b[32mLIVE\\rDONE');sys.stdout.flush()"
        command = shlex.quote(sys.executable)+' -c '+shlex.quote(program)
        pid, master = spawn_pty(command,cwd=None,env=os.environ.copy())
        chunks=[]
        self.assertEqual(drain_pty(pid,master,chunks.append),0)
        output=b''.join(chunks)
        self.assertIn(b'TTY=True',output)
        self.assertIn(b'\x1b[32mLIVE\rDONE',output)

    def test_readers_do_not_consume_each_others_output(self):
        hub=TerminalHub();hub.begin('task');hub.append('task','hello 中文')
        left=hub.read('task');right=hub.read('task')
        self.assertEqual(left,right)
        hub.finish('task');self.assertTrue(hub.read('task')['closed'])


class PromptTests(unittest.TestCase):
    def test_persistence_ownership_edit_and_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'platform.db'
            db=PlatformDatabase(path)
            p=db.save_prompt('alice',{'title':'Review','content':'Check edge cases','favorite':True,'model':'test-model'})
            self.assertEqual(PlatformDatabase(path).list_prompts('alice')[0]['content'],'Check edge cases')
            self.assertEqual(db.list_prompts('bob'),[])
            with self.assertRaises(ValueError):
                db.save_prompt('bob',{'title':'oops','content':'changed'},p['id'])
            self.assertFalse(db.archive_prompt('bob',p['id']))
            db.save_prompt('alice',{'title':'Review 2','content':'updated'},p['id'])
            self.assertEqual(db.list_prompts('alice')[0]['title'],'Review 2')
            self.assertTrue(db.archive_prompt('alice',p['id']))
            self.assertEqual(db.list_prompts('alice'),[])

class NativeRunnerTests(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'POSIX PTY')
    def test_task_lifecycle_and_view_without_browser(self):
        import time
        from app.config import Settings
        from app.state import TaskStore
        from app.runner import TaskManager
        from app.terminal_runtime import terminal_hub
        with tempfile.TemporaryDirectory() as directory:
            store=TaskStore(Path(directory)/'tasks.json')
            settings=Settings(mode='local', docker_mode_enabled=False, auto_restart_enabled=False)
            manager=TaskManager(settings,store)
            try:
                command=shlex.quote(sys.executable)+' -c '+shlex.quote("import sys,time;print('\\x1b[36mHELLO\\x1b[0m',flush=True);time.sleep(.1)")
                task=manager.create_and_start({'title':'PTY test','prompt':'literal $(do not execute)', 'command':command,'terminal_mode':True,'managed':False,'workspace':{'project_dir':directory}})
                deadline=time.time()+5
                while store.get_task(task.id).status=='running' and time.time()<deadline:
                    time.sleep(.02)
                self.assertEqual(store.get_task(task.id).status,'succeeded')
                self.assertFalse(store.get_task(task.id).metadata['auto_restart'])
                data=terminal_hub.read(task.id)
                self.assertIn(b'\x1b[36mHELLO',base64.b64decode(data['data']))
                self.assertTrue(data['closed'])
            finally:
                manager._session_health_stop.set()
                store.flush()

class NativeWorkerTests(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'POSIX worker')
    def test_worker_pty_and_pipe_capture(self):
        import time
        from app.mac_worker_service import WorkerRegistry
        from app.terminal_runtime import terminal_hub
        with tempfile.TemporaryDirectory() as directory:
            registry=WorkerRegistry(allowed_roots=[Path(directory)])
            for pty_mode in [True, False]:
                task_id='test-worker-'+str(pty_mode)
                command=shlex.quote(sys.executable)+' -c '+shlex.quote("import sys;sys.stdout.write('\\x1b[33mraw-no-newline');sys.stdout.flush()")
                registry.start({'id':task_id,'workspace':directory,'command':command,'prompt':'test','terminal_mode':pty_mode})
                deadline=time.time()+5
                while registry.inspect(task_id)['state']=='running' and time.time()<deadline:
                    time.sleep(.02)
                self.assertEqual(registry.inspect(task_id)['state'],'succeeded')
                snapshot=terminal_hub.read(task_id)
                self.assertEqual(snapshot['kind'],'pty' if pty_mode else 'output')
                self.assertIn(b'\x1b[33mraw-no-newline',base64.b64decode(snapshot['data']))
