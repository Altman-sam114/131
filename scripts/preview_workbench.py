"""Token-free workbench preview. All task execution uses the simulator."""
import json
import os
import sys
import tempfile
import time
from pathlib import Path
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
data=Path(os.environ['CONSOLE_PREVIEW_DATA_DIR']).expanduser().resolve() if os.environ.get('CONSOLE_PREVIEW_DATA_DIR') else Path(tempfile.mkdtemp(prefix='fleet-workbench-demo-')).resolve()
data.mkdir(parents=True,exist_ok=True)
os.environ['CODEX_CLUSTER_DATA_DIR']=str(data)
os.environ['CODEX_WORKSPACE_ROOT']=str(data/'projects')
os.environ['CODEX_CONTROL_CODEX_HOME']=str(data/'empty-codex')
os.environ['CODEX_SIMULATOR_STEP_SECONDS']='1.3'
(data/'settings.json').write_text(json.dumps({'api_key_monitor_enabled':False,'auto_recover_enabled':True,'throughput_scheduler_enabled':False,'use_external_codex_config':False,'external_codex_path':str(data/'empty-codex'),'recovery_backoff_seconds':1,'recovery_confirm_seconds':1}))
from app.server import create_server
from app.config import Settings
from app.terminal_runtime import terminal_hub
server=create_server(Settings(mode='simulator',port=int(os.environ.get('CONSOLE_PREVIEW_PORT','18084')),auto_restart_enabled=True,docker_mode_enabled=False))
c=server.control
fixtures=[('Fleet Console','完善项目与聊天工作台','让任务像聊天一样自然：按项目管理会话，查看 CLI 进度，并把目标、恢复和时间安排放在触手可及的位置。','我已经梳理了这轮改进的三个重点：\n\n✓ 项目与聊天集中管理，保留完整的会话关联。\n✓ 目标、429 重连与预约启动接入统一管控。\n✓ 提示词支持查看、复用和编辑，模型选项可以直接切换。\n\n你可以在下方继续补充要求，或打开右侧的智能管控调整时间安排。'),('Fleet Console','检查移动端交互','检查手机窄窗口下的任务列表、输入框和操作菜单。','窄窗口采用项目抽屉和控制抽屉，聊天与输入框保留在主界面。'),('Design System','整理色彩与组件规范','整理深色主题、语义色和组件状态。','已整理紫色操作、绿色运行、琥珀色预约和红色异常四组语义色。'),('API Platform','接口重试与错误处理','验证429和网络断线后的恢复策略。','重试策略已拆分为等待时间和重试上限。')]
if not c.store.project_tasks():
    for index,(project,title,prompt,response) in enumerate(fixtures):
        path=data/'projects'/project;path.mkdir(parents=True,exist_ok=True)
        c.platform_db.save_project('admin',str(path),project)
        task=c.manager.create_task_record({'title':title,'prompt':prompt,'goal':prompt if index==0 else '', 'workbench':True,'managed':True,'auto_restart':True,'auto_continue_goal':False,'max_restart_attempts':3,'recover_delay_seconds':30,'workspace':{'project_dir':str(path)},'user':{'name':'admin','role':'admin','group':'platform'}})
        c.store.transition_task(task.id,'running');c.store.patch_task(task.id,session_id='sim-demo-'+str(index))
        c.store.add_log_event(task.id,json.dumps({'type':'item.completed','item':{'type':'agent_message','text':response}},ensure_ascii=False))
        c.store.transition_task(task.id,'succeeded',message='模拟会话演示完成')
        terminal_hub.begin(task.id,kind='simulator',pid=None);terminal_hub.append(task.id,'\x1b[38;5;111mCODEX FLEET · 模拟执行\x1b[0m\r\n\r\n'+response.replace('\n','\r\n'));terminal_hub.finish(task.id)
c.store.flush()
print(f'SIMULATOR ONLY (no Codex process, no tokens): http://127.0.0.1:{server.server_port}\nData: {data}',flush=True)
try:
    server.serve_forever()
except KeyboardInterrupt:
    pass
finally:
    c._scheduler_stop.set();c._throughput_stop.set();c.manager._session_health_stop.set()
    for t in c.store.project_tasks():
        if t['status'] in {'pending','running','queued','waiting_recovery'}:c.manager.stop_task(t['id'])
    c.store.flush();server.server_close()
