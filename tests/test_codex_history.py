"""Read-only source contracts; no Codex CLI or paid API is invoked."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.codex_history import CodexHistory, WINDOW
from app.database import PlatformDatabase
from app.storage import StorageManager


def fixture(home):
    (home/'sessions').mkdir(parents=True)
    log=home/'sessions'/'test.jsonl'
    messages=[{'type':'response_item','timestamp':'2026-09-19T00:00:00Z','payload':{'type':'message','role':'user' if i%2==0 else 'assistant','content':[{'type':'input_text' if i%2==0 else 'output_text','text':f'message {i}'}]}} for i in range(95)]
    log.write_text(''.join(json.dumps(x)+'\n' for x in messages))
    with sqlite3.connect(home/'state_5.sqlite') as c:
        c.executescript('create table threads (id text, cwd text, rollout_path text, title text, source text, updated_at integer, created_at integer, archived integer, project_id text, is_pinned integer); create table projects(id text,name text); create table project_roots(project_id text,position integer,path text);')
        c.execute('insert into projects values(?,?)',('p','Modern Project'))
        c.execute('insert into project_roots values(?,?,?)',('p',0,str(home.parent/'project')))
        c.executemany('insert into threads values(?,?,?,?,?,?,?,?,?,?)',[(rid,str(home.parent/'worktree'),str(log),title,source,100,90,archived,'p',pin) for rid,title,source,archived,pin in [('root','A','vscode',0,1),('archive','B','cli',1,0),('child','Child','{"subagent":{}}',0,0)]])
    return log


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve();self.home=self.root/'codex';self.log=fixture(self.home)
        self.db=PlatformDatabase(self.root/'platform.db');self.history=CodexHistory(self.db,self.home)
    def tearDown(self): self.tmp.cleanup()

    def test_idempotent_sync_preserves_source_and_local_overlays(self):
        before={p:p.read_bytes() for p in self.home.rglob('*') if p.is_file()}
        result=self.history.sync();self.assertEqual(result['threads'],2);self.assertEqual(result['skipped_subagents'],1)
        self.assertEqual(self.history.tasks('admin')[0]['metadata']['conversation_project'],str(self.root/'project'))
        self.history.organize('admin','root',{'title':'Local name','archived':True,'pinned':False})
        self.history.sync();self.assertEqual(len(self.history.tasks('admin')),2)
        self.assertEqual(self.history.record('admin','root')['title'],'Local name');self.assertEqual(self.history.record('other','root')['title'],'A')
        self.assertEqual(before,{p:p.read_bytes() for p in before})
        self.assertTrue(all(t['status']=='history' for t in self.history.tasks('admin')))

    def test_backward_pages_exactly_once_and_ignore_private_or_duplicate_events(self):
        with self.log.open('a') as f:
            for event in [{'type':'response_item','payload':{'type':'message','role':'developer','content':[{'type':'input_text','text':'SECRET'}]}}, {'type':'response_item','payload':{'type':'reasoning','encrypted_content':'SECRET'}}, {'type':'event_msg','payload':{'type':'item_completed','item':{'text':'DUPLICATE'}}}]:f.write(json.dumps(event)+'\n')
        self.history.sync();cursor='';texts=[]
        while True:
            page=self.history.page('admin','root',cursor);texts=[x['text'] for x in page['events']]+texts
            cursor=page['older_cursor']
            if not cursor:break
        self.assertEqual(texts,[f'message {i}' for i in range(95)])
        self.assertLessEqual(page['scanned_bytes'],WINDOW*8)

    def test_log_path_and_cursor_safety(self):
        self.history.sync();page=self.history.page('admin','root');cursor=page['older_cursor']
        self.log.write_text('short\n')
        with self.assertRaises(ValueError):self.history.page('admin','root',cursor)
        with sqlite3.connect(self.home/'state_5.sqlite') as c:c.execute('update threads set rollout_path=?',(str(self.root/'outside.jsonl'),))
        (self.root/'outside.jsonl').write_text('private')
        self.history.sync()
        with self.assertRaises(ValueError):self.history.page('admin','root')
        with self.assertRaises(ValueError):self.history.page('admin','root','bad')

    def test_large_partial_and_malformed_lines_make_progress(self):
        self.log.write_bytes(b'not json\n'+b'x'*(WINDOW*3)+b'\n'+self.log.read_bytes()+b'{"partial":')
        self.history.sync();cursor='';seen=set()
        for _ in range(12):
            page=self.history.page('admin','root',cursor)
            cursor=page['older_cursor']
            if not cursor:break
            self.assertNotIn(cursor,seen);seen.add(cursor)
        else:self.fail('cursor did not terminate')

    def test_missing_database_keeps_catalog_and_legacy_fields(self):
        self.history.sync()
        self.home.joinpath('state_5.sqlite').rename(self.home/'old.db')
        with self.assertRaises(ValueError):self.history.sync()
        self.assertEqual(len(self.history.tasks('admin')),2)
        with sqlite3.connect(self.home/'state_1.sqlite') as c:
            c.execute('create table threads(id text,cwd text,rollout_path text)')
            c.execute('insert into threads values(?,?,?)',('legacy','/project',str(self.log)))
        self.history.sync();self.assertEqual(self.history.record('admin','legacy')['title'],'未命名会话')


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve();self.storage=StorageManager()
        self.cache=self.root/'__pycache__';self.cache.mkdir();(self.cache/'x.pyc').write_bytes(b'x'*100)
        (self.root/'source.py').write_bytes(b'x'*20)
    def tearDown(self):self.tmp.cleanup()
    def test_inventory_symlink_and_cleanup_protection(self):
        (self.root/'loop').symlink_to(self.root,target_is_directory=True)
        scan=self.storage.scan(self.root,allow_cleanup=True)
        self.assertEqual(scan['bytes'],120);self.assertEqual(scan['skipped'],1)
        self.assertEqual(scan['candidates'][0]['path'],str(self.cache))
        with self.assertRaises(ValueError):self.storage.trash(scan['plan_id'],[str(self.root/'source.py')])
        with self.assertRaises(ValueError):self.storage.trash(scan['plan_id'],[str(self.cache)],active_paths=[self.root])
        self.assertEqual(self.storage.scan(self.root,allow_cleanup=False)['candidates'],[])
    def test_trash_is_recoverable_command_and_plan_is_single_use(self):
        import subprocess
        scan=self.storage.scan(self.root,allow_cleanup=True)
        calls=[]
        def run(args,**kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args,1 if args[0]=='git' else 0,stdout='',stderr='')
        with patch('app.storage.shutil.which',return_value='/usr/bin/trash'),patch('app.storage.subprocess.run',side_effect=run):
            result=self.storage.trash(scan['plan_id'],[str(self.cache)])
            self.assertEqual(result['moved'],[str(self.cache)])
            self.assertEqual(calls[-1],['/usr/bin/trash',str(self.cache)])
            with self.assertRaises(ValueError):self.storage.trash(scan['plan_id'],[str(self.cache)])
            expired=self.storage.scan(self.root,allow_cleanup=True)
            self.storage.plans[expired['plan_id']]['expires']=0
            with self.assertRaises(ValueError):self.storage.trash(expired['plan_id'],[str(self.cache)])
    def test_changed_and_tracked_directories_are_rejected(self):
        import subprocess
        scan=self.storage.scan(self.root,allow_cleanup=True)
        with patch('app.storage.shutil.which',return_value='trash'),patch('app.storage.subprocess.run',side_effect=[subprocess.CompletedProcess([],0,stdout=str(self.root)),subprocess.CompletedProcess([],0,stdout=b'tracked.py')]):
            with self.assertRaises(ValueError):self.storage.trash(scan['plan_id'],[str(self.cache)])
        (self.cache/'new').write_text('changed')
        with self.assertRaises(ValueError):self.storage.trash(scan['plan_id'],[str(self.cache)])
