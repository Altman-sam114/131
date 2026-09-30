"""Synchronize the local App catalog without starting a server, runner, or Codex."""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.codex_history import CodexHistory
from app.database import PlatformDatabase

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--codex-home', default=os.environ.get('CODEX_HISTORY_HOME', str(Path.home()/'.codex')))
parser.add_argument('--data-dir', default=str(Path.home()/'.local/share/k8scodex/workbench'))
args = parser.parse_args()
database = PlatformDatabase(Path(args.data_dir).expanduser().resolve()/'platform.db')
try:
    result = CodexHistory(database, args.codex_home).sync()
except (ValueError, OSError) as error:
    parser.exit(1, f'Sync failed: {error}\n')
print(json.dumps({'threads': result['threads'], 'projects': len(result['projects']),
                  'skipped_subagents': result['skipped_subagents'], 'warnings': result['warnings']}, ensure_ascii=False))
