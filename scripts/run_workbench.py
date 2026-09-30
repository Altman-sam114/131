"""Start a native CLI workbench with its own persistent state, without bulk resume."""
import argparse
import json
import os
from pathlib import Path
import sys
import shutil
import subprocess

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--port', type=int, default=18084)
parser.add_argument('--data-dir', default=str(Path.home() / '.local/share/k8scodex/workbench'))
parser.add_argument('--workspace', default=str(root.parent))
parser.add_argument('--keep-awake', action='store_true', help='Prevent macOS idle sleep while the workbench is running')
args = parser.parse_args()
if args.keep_awake and (sys.platform != 'darwin' or not shutil.which('caffeinate')):
    parser.error('--keep-awake requires macOS caffeinate')
data = Path(args.data_dir).expanduser().resolve()
data.mkdir(parents=True, exist_ok=True)
os.environ['CODEX_CLUSTER_DATA_DIR'] = str(data)
os.environ['CODEX_CLUSTER_MODE'] = 'local-win' if os.name == 'nt' else 'local'
os.environ['CODEX_CLUSTER_PORT'] = str(args.port)
os.environ['CODEX_DOCKER_MODE_ENABLED'] = 'false'
os.environ['CODEX_WORKSPACE_ROOT'] = str(Path(args.workspace).expanduser().resolve())
os.environ.setdefault('CODEX_LOCAL_FOLDER_ROOTS', str(Path(args.workspace).expanduser().resolve()))
settings_file = data/'settings.json'
if not settings_file.exists():
    settings_file.write_text(json.dumps({'local_docker_mode':False,'throughput_scheduler_enabled':False,'api_key_monitor_enabled':False,'use_external_codex_config':False,'auto_recover_enabled':True}, ensure_ascii=False), encoding='utf-8')
from app.config import Settings
from app.server import create_server
server = create_server(Settings())
server.control.platform_db.save_project('admin', str(root), root.name)
print(f'Native CLI workbench: http://127.0.0.1:{args.port} (state: {data})', flush=True)
print(f'Automation calendar: http://127.0.0.1:{args.port}/#automations', flush=True)
awake_process = None
try:
    if args.keep_awake:
        awake_process = subprocess.Popen(['caffeinate', '-i', '-w', str(os.getpid())])
        print('Keep awake enabled while this service runs. Closing the browser does not stop schedules.', flush=True)
    server.serve_forever()
except KeyboardInterrupt:
    pass
finally:
    if awake_process and awake_process.poll() is None:
        awake_process.terminate()
        try:
            awake_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            awake_process.kill()
            awake_process.wait()
    server.control._scheduler_stop.set()
    server.control._throughput_stop.set()
    server.control.manager._session_health_stop.set()
    server.control.store.flush()
    server.server_close()
