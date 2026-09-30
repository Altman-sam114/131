"""Isolated UI fixture: python3 scripts/preview_console.py (never runs Codex)."""
import json
import os
import sys
import shlex
import threading
import signal
import time
import math
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
preview_dir = Path(tempfile.mkdtemp(prefix='k8scodex-preview-'))
os.environ['CODEX_CLUSTER_DATA_DIR'] = str(preview_dir)
os.environ['CODEX_WORKSPACE_ROOT'] = str(preview_dir / 'workspaces')
os.environ['CODEX_CONTROL_CODEX_HOME'] = str(preview_dir / 'empty-codex')
(preview_dir / 'settings.json').write_text(json.dumps({
    'api_key_monitor_enabled': False, 'auto_recover_enabled': False,
    'throughput_scheduler_enabled': False, 'external_codex_path': str(preview_dir / 'empty-codex'),
}))
from app.config import Settings
from app.server import create_server
server = create_server(Settings(port=int(os.environ.get('CONSOLE_PREVIEW_PORT', '18086')), mode='simulator', auto_restart_enabled=False))
store = server.control.store
fixtures = [
    ('API 服务 · 回归检查', 'running', 28460, '检查接口行为并补充回归测试'),
    ('控制台 · 交互与可访问性', 'running', 12720, '检查键盘操作与移动端布局'),
    ('数据管道 · 异常重试', 'waiting_recovery', 8640, '验证重试规则与错误日志'),
    ('文档站 · 内容整理', 'pending', 0, '整理部署与运维文档'),
    ('支付服务 · 类型检查', 'succeeded', 35920, '完成类型检查并报告结果'),
    ('工作区 · 依赖审计', 'succeeded', 18400, '检查依赖与许可证'),
]
for index, (title, status, tokens, prompt) in enumerate(fixtures):
    task = store.create_task(title, prompt, metadata={
        'model': 'gpt-5.6-sol', 'auto_restart': False,
        'user': {'name': 'admin', 'role': 'admin', 'group': 'platform'},
        'runtime': {'tokens': tokens, 'traffic_rx_bytes': tokens * 28, 'traffic_tx_bytes': tokens * 3},
        'workspace': {'project_dir': str(preview_dir / 'workspaces' / ['platform-api', 'fleet-console', 'data-pipeline'][index % 3])},
    })
    if status != 'pending':
        store.transition_task(task.id, 'running')
        if status != 'running':
            store.transition_task(task.id, status)
    store.add_log_event(task.id, '这是独立的模拟演示数据；未启动真实 Codex CLI。')
    if status == 'running':
        store.add_log_event(task.id, prompt, event_type='input')
        store.add_log_event(task.id, json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '已完成项目结构检查，正在核对测试结果与任务约束。\n接下来检查异常路径，完成后汇总变更。'}}))
        store.add_log_event(task.id, json.dumps({'type': 'item.completed', 'item': {'type': 'command_execution', 'command': 'python3 -m unittest discover -s tests', 'aggregated_output': '演示工具输出：测试运行中。此处是 fixture，并非真实执行记录。'}}))
    if status == 'waiting_recovery':
        store.add_log_event(task.id, '模拟上游限流，等待恢复。', level='warning', http_status=429)
from app.terminal_runtime import terminal_hub, spawn_pty, drain_pty
# Real PTY, deterministic demo process: no Codex or upstream calls.
demo_task = store.list_tasks(limit=100)[-1]
store.patch_task(demo_task['id'], metadata={'terminal_mode': True})
program = """import sys,time
for i in range(2400):
 print('\\x1b[2J\\x1b[H',end='')
 print('\\x1b[1;36mOpenAI Codex  ·  TERMINAL TRANSPORT DEMO\\x1b[0m')
 print('Real PTY output / isolated fixture / no upstream execution\\r\\n')
 print('> Check API behavior and add regression coverage\\r\\n')
 print('\\x1b[32m  ✓ Workspace inspected\\x1b[0m')
 print('\\x1b[35m  ◇ Running checks — frame %d\\x1b[0m' % i)
 print('    [ '+ '━'*(i%30) + ' '*(30-i%30)+' ]')
 print('\\r\\n  $ python3 -m unittest discover -s tests')
 print('  Viewer preserves ANSI color, cursor movement and redraws.')
 print('\\r\\n  This is a demo process, not a real Codex run.')
 sys.stdout.flush();time.sleep(.5)
"""
pid, master = spawn_pty(shlex.quote(sys.executable) + ' -c ' + shlex.quote(program), cwd=str(preview_dir), env=os.environ.copy())
terminal_hub.begin(demo_task['id'], kind='pty', pid=pid)
def collect_demo():
    drain_pty(pid, master, lambda chunk: terminal_hub.append(demo_task['id'], chunk))
    terminal_hub.finish(demo_task['id'])
threading.Thread(target=collect_demo, daemon=True).start()
for title, content, model in [('代码审查', '检查当前改动，优先识别行为回归与缺失的边界处理。给出文件位置、复现条件和修复建议。', 'gpt-5.6-sol'), ('界面与交互', '检查响应式布局、颜色对比度、键盘操作和错误状态。用实际界面验证结果。', 'gpt-5.6-luna'), ('发布前检查', '核对构建、测试、配置与回滚步骤。列出尚未验证的风险。', 'gpt-5.6-terra')]:
    server.control.platform_db.save_prompt('admin', {'title':title,'content':content,'model':model,'favorite':True})
# Deterministic chart fixtures; this entire server is explicitly a simulator.
now = time.time()
server.control._stats_samples = [{
    'ts':now-(59-i)*5, 'traffic_rx_bytes':sum(item[2]*28 for item in fixtures)-(59-i)*18000+int(5000*(math.sin(i/5)-math.sin(59/5))),
    'traffic_tx_bytes':sum(item[2]*3 for item in fixtures)-(59-i)*5000, 'disk_read_bytes':i*12000,
    'disk_write_bytes':i*8000+int(3000*math.sin(i/4)),
    'status_counts':{'running':2,'succeeded':int(i>=35)+int(i>=50),'waiting_recovery':1},
    'running':2,'waiting_recovery':1,'completion_rate_per_min':.4,
    'avg_running_duration_seconds':i*5,
} for i in range(60)]
server.control._last_stats_sample_at = now
store.flush()
print(f'Isolated simulator preview: http://127.0.0.1:{server.server_port}', flush=True)
try:
    server.serve_forever()
except KeyboardInterrupt:
    pass
finally:
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    server.control._scheduler_stop.set()
    server.control._throughput_stop.set()
    store.flush()
    server.server_close()
