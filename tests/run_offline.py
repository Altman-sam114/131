"""Offline regression entrypoint: deny external sockets and installed Codex CLIs.

Usage: python3 tests/run_offline.py [unittest module ... | --smoke]
The guard is installed before importing application/test modules. Child programs
are deterministic fixture CLIs or test processes, never model sessions.
"""
import ipaddress
import os
from pathlib import Path
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
_fixture_root = Path(tempfile.mkdtemp(prefix='k8scodex-offline-'))
os.environ['CODEX_CLUSTER_DATA_DIR'] = str(_fixture_root / 'data')
os.environ['CODEX_WORKSPACE_ROOT'] = str(_fixture_root / 'workspaces')
os.environ['CODEX_CONTROL_CODEX_HOME'] = str(_fixture_root / 'empty-codex')
sys.path.insert(0, str(ROOT))
_original_connect = socket.socket.connect
_original_connect_ex = socket.socket.connect_ex
_original_popen = subprocess.Popen.__init__


def _allowed(address):
    if isinstance(address, (str, bytes)):  # local Unix socket
        return True
    host = address[0]
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _connect(self, address):
    if not _allowed(address):
        raise RuntimeError('OFFLINE TEST: external network connection denied')
    return _original_connect(self, address)


def _connect_ex(self, address):
    if not _allowed(address):
        raise RuntimeError('OFFLINE TEST: external network connection denied')
    return _original_connect_ex(self, address)


def _popen(self, args, *positional, **kwargs):
    words = shlex.split(args) if isinstance(args, str) else list(args)
    for word in words:
        name = Path(str(word)).name.lower()
        if name in {'codex', 'codex.exe', 'codex.cmd', 'codex.bat', 'codex.ps1'}:
            env = kwargs.get('env') or os.environ
            executable = Path(shutil.which(str(word), path=env.get('PATH')) or str(word)).resolve()
            if not executable.is_relative_to(Path(tempfile.gettempdir()).resolve()):
                raise RuntimeError('OFFLINE TEST: installed Codex CLI denied')
    return _original_popen(self, args, *positional, **kwargs)


socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex
subprocess.Popen.__init__ = _popen
if __name__ == '__main__':
    if '--smoke' in sys.argv:
        runpy.run_path(str(ROOT / 'tests/smoke.py'), run_name='__main__')
    else:
        suite = (unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:]) if len(sys.argv) > 1
                 else unittest.defaultTestLoader.discover(str(ROOT / 'tests'), pattern='test_*.py', top_level_dir=str(ROOT)))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(not result.wasSuccessful())
