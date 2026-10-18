"""Isolated simulator UI fixture. No installed CLI, provider or auth probe."""
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
# Install the offline guards before application imports.
from tests import run_offline
from app.config import Settings
from app.server import create_server
from app.orchestration.runner import SimulatorRunner

root=Path(tempfile.mkdtemp(prefix='k8scodex-workflow-preview-')).resolve()
class PreviewSettings(Settings):
    @property
    def data_dir(self):return root
    @property
    def tasks_file(self):return root/'tasks.json'
    @property
    def settings_file(self):return root/'settings.json'
(root/'settings.json').write_text(json.dumps({'throughput_scheduler_enabled':False,'api_key_monitor_enabled':False,'auto_recover_enabled':False,'use_external_codex_config':False,'local_docker_mode':False}))
for folder in ('queue','longterm','new-project'):(root/folder).mkdir()
server=create_server(PreviewSettings(mode='simulator',host='127.0.0.1',port=int(os.environ.get('CONSOLE_PREVIEW_PORT','18089')),workspace_root=root,local_folder_roots=[root],auto_restart_enabled=False,docker_mode_enabled=False))
workflow=server.control.workflow
queue=workflow.create_project('admin',{'name':'队列模拟验收','workspace':str(root/'queue'),'mode':'queue','default_review_policy':'manual'})
for title in ('任务 A','任务 B','任务 C'):
    workflow.create_task('admin',queue['id'],{'title':title,'objective':'仅验证模拟工作流','acceptance':[{'id':'review','description':'检查 fixture 结果'}]})
longterm=workflow.create_project('admin',{'name':'长期目标模拟验收','workspace':str(root/'longterm'),'mode':'long_term','default_review_policy':'manual'})
workflow.create_task('admin',longterm['id'],{'title':'持续目标','objective':'仅在已声明范围内推进','acceptance':[{'id':'review','description':'检查 fixture 结果'}]})
workflow.runner=SimulatorRunner([{'outcome':'complete','ticks':0}]*100)
print(json.dumps({'url':f'http://127.0.0.1:{server.server_port}','workspace':str(root),'simulator':True,'queue_id':queue['id'],'longterm_id':longterm['id']},ensure_ascii=False),flush=True)
try:server.serve_forever()
except KeyboardInterrupt:pass
finally:
    server.control._scheduler_stop.set();server.control._throughput_stop.set();server.control.manager._session_health_stop.set();workflow.close();server.control.store.flush();server.server_close()
