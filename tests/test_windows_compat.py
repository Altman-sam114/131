"""Portable contracts; actual Windows ConPTY acceptance is a separate step."""
import base64
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from app.platform_compat import split_windows_command, windows_process_argv, project_identity, project_label
from app.terminal_runtime import iter_pipe_output, terminal_hub, spawn_windows_terminal, drain_windows_terminal
from app.runner import managed_codex_command


class WindowsCompatibilityTests(unittest.TestCase):
    def test_argv_roundtrip(self):
        values = ['', '中文路径', 'C:\\Program Files\\Codex\\', '\\\\server\\共享\\目录',
                  'hello "quoted" world', 'a\\\\"b', '%PATH% & !name!', 'model_reasoning_effort="high"']
        for value in values:
            argv = ['C:\\Program Files\\codex.exe', '--config', value]
            self.assertEqual(split_windows_command(subprocess.list2cmdline(argv)), argv)
        with self.assertRaises(ValueError):
            split_windows_command('codex "unclosed')

    def test_windows_project_identity(self):
        self.assertEqual(project_identity('C:/Users/Test/项目/'), project_identity('c:\\users\\test\\项目'))
        self.assertEqual(project_label('\\\\server\\share\\项目\\'), '项目')

    def test_managed_absolute_executable_preserves_config_quotes(self):
        command = subprocess.list2cmdline(['C:\\Program Files\\codex.exe', 'exec'])
        argv = split_windows_command(managed_codex_command(command, '5.5', 'high', False, windows=True))
        self.assertEqual(argv[0], 'C:\\Program Files\\codex.exe')
        self.assertIn('--yolo', argv)
        self.assertNotIn('model_reasoning_effort="high"', argv)

    def test_npm_shim_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            shim = Path(directory)/'codex.cmd'
            entry = Path(directory)/'node_modules/@openai/codex/bin/codex.js'
            entry.parent.mkdir(parents=True); entry.write_text('')
            with patch('app.platform_compat.shutil.which', side_effect=lambda name: str(shim) if name == 'codex' else '/node.exe'):
                self.assertEqual(windows_process_argv('codex "中文 & %PATH%"'), ['/node.exe', str(entry), '中文 & %PATH%'])
        with self.assertRaises(ValueError):
            windows_process_argv('other.cmd')

    def test_standard_process_preserves_special_arguments(self):
        expected = '中文 "quoted" %PATH% ! & C:\\Some Dir\\'
        command = subprocess.list2cmdline([sys.executable, '-c', 'import sys; print(sys.argv[1])', expected])
        result = subprocess.run(windows_process_argv(command), capture_output=True, encoding='utf-8', check=True, env={**os.environ,'PYTHONUTF8':'1'})
        self.assertEqual(result.stdout.strip(), expected)

    def test_split_multibyte_output_and_ansi(self):
        raw = '\x1b[32m中文\r\n'.encode('cp936')
        stream = Mock(); stream.fileno.return_value = 123
        with patch('app.terminal_runtime.os.read', side_effect=[bytes([b]) for b in raw]+[b'']):
            lines = list(iter_pipe_output(stream, 'windows-encoding', encoding='cp936'))
        self.assertEqual(''.join(lines), '\x1b[32m中文\r\n')
        self.assertEqual(base64.b64decode(terminal_hub.read('windows-encoding')['data']).decode(), ''.join(lines))
        stream.close.assert_called_once()

    def test_conpty_adapter_contract(self):
        module = Mock()
        with patch.dict(sys.modules, {'winpty': module}):
            spawn_windows_terminal(['codex.exe', '中文'], cwd='C:\\项目', env={'PATH':'bin'})
        module.PtyProcess.spawn.assert_called_once_with(['codex.exe','中文'], cwd='C:\\项目', env={'PATH':'bin'}, dimensions=(32,120), backend='0')
        process = Mock(); process.read.side_effect = ['\x1b[32m中文', EOFError()]; process.wait.return_value = 0
        chunks = []
        self.assertEqual(drain_windows_terminal(process, chunks.append), 0)
        self.assertEqual(b''.join(chunks).decode(), '\x1b[32m中文')
        process.fileobj.close.assert_called_once(); process._server.close.assert_called_once()

    def test_recovery_preserves_absolute_executable(self):
        from app.kubernetes import recovery_command
        source = subprocess.list2cmdline(['C:\\Program Files\\codex.exe', 'exec', '--config', 'model_reasoning_effort="high"'])
        result = split_windows_command(recovery_command(source, 'windows/session:fixture', windows=True))
        self.assertEqual(result[:3], ['C:\\Program Files\\codex.exe', 'exec', 'resume'])
        self.assertIn('--yolo', result)
        self.assertEqual(result[-2:], ['windows/session:fixture', '-'])
        self.assertNotIn('model_reasoning_effort="high"', result)

    @unittest.skipUnless(os.name == 'nt', 'Windows host acceptance only')
    def test_real_windows_conpty(self):
        from app.terminal_runtime import windows_terminal_available
        if not windows_terminal_available():
            self.skipTest('Install requirements-windows.txt for ConPTY acceptance')
        process = spawn_windows_terminal([sys.executable, '-c', "print('Windows 中文 terminal', flush=True)"], cwd=None, env={**os.environ, 'PYTHONUTF8':'1'})
        chunks = []
        self.assertEqual(drain_windows_terminal(process, chunks.append), 0)
        self.assertIn('Windows 中文 terminal', b''.join(chunks).decode('utf-8'))
