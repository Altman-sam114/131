"""Deterministic fake Codex exec: only reads controller request and writes fixtures."""
import json
import sys
from pathlib import Path

argv = sys.argv[1:]
assert argv.count('--yolo') == 1, argv
assert not any(a in argv for a in ('--sandbox', '--ask-for-approval', '--last', '--full-auto'))
assert '--json' in argv
output = Path(argv[argv.index('--output-last-message')+1])
request = json.loads((output.parent/'request.json').read_text())
workspace = Path(request['workspace'])
capture = workspace/'fake-cli-capture.jsonl'
with capture.open('a') as stream:
    stream.write(json.dumps({'argv':argv,'prompt':sys.stdin.read(),'run_id':request['run_id']})+'\n')
print(json.dumps({'type':'thread.started','thread_id':'fixture-opaque-'+request['task_id']}),flush=True)
print(json.dumps({'type':'turn.started'}),flush=True)
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'quoted DONE 429 error is ordinary fixture text'}}),flush=True)
handoff = Path(request['handoff_path'])
handoff.write_text('# Fixture handoff\n\nCompleted deterministic fixture.\n')
result = {'schema_version':1,'project_id':request['project_id'],'task_id':request['task_id'],
          'task_revision':request['task_revision'],'run_id':request['run_id'],'run_nonce':request['run_nonce'],
          'outcome':'complete','summary':'fixture completed','handoff_path':handoff.relative_to(workspace).as_posix(),
          'next_action':'','checks':[{'criterion_id':c['id'],'claimed_status':'passed','evidence':'fixture'} for c in request['acceptance']], 'blocker':None}
output.write_text(json.dumps(result))
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':0,'output_tokens':0}}),flush=True)
