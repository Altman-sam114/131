"""Portable Windows command/path rules, testable without a Windows host."""
import ntpath
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path


def split_windows_command(command: str) -> list[str]:
    """Parse MS C runtime argv quoting; do not treat backslashes as POSIX escapes.

    This is an argv parser, not a cmd.exe or PowerShell script interpreter.
    """
    args, index, size = [], 0, len(command)
    while index < size:
        while index < size and command[index] in ' \t':
            index += 1
        if index == size:
            break
        current, quoted = [], False
        while index < size:
            char = command[index]
            if char in ' \t' and not quoted:
                break
            if char == '\\':
                start = index
                while index < size and command[index] == '\\':
                    index += 1
                count = index-start
                if index < size and command[index] == '"':
                    current.append('\\'*(count//2))
                    if count % 2:
                        current.append('"'); index += 1
                    else:
                        quoted = not quoted; index += 1
                else:
                    current.append('\\'*count)
                continue
            if char == '"':
                if quoted and index+1 < size and command[index+1] == '"':
                    current.append('"'); index += 2
                else:
                    quoted = not quoted; index += 1
                continue
            current.append(char); index += 1
        if quoted:
            raise ValueError('Windows command has an unclosed double quote')
        args.append(''.join(current))
    return args


def command_argv(command, *, windows=False):
    return split_windows_command(command) if windows else shlex.split(command)


def join_command(argv, *, windows=False):
    return subprocess.list2cmdline(argv) if windows else shlex.join(argv)


def windows_process_argv(command: str) -> list[str]:
    """Resolve npm's Codex shim without cmd.exe expanding %, !, & or quoting."""
    args = split_windows_command(command)
    if not args:
        raise ValueError('command is required')
    explicit_shell = ntpath.basename(args[0]).lower() in {'cmd', 'cmd.exe', 'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe'}
    if not explicit_shell and any(arg in {'|','||','&&','>','>>','<','&'} for arg in args):
        raise ValueError('Windows native commands use argv; run shell scripts explicitly with powershell.exe or cmd.exe')
    executable = shutil.which(args[0]) or args[0]
    suffix = ntpath.splitext(executable)[1].lower()
    if suffix in {'.cmd', '.bat', '.ps1'}:
        if ntpath.basename(executable).lower() not in {'codex.cmd','codex.bat','codex.ps1'}:
            raise ValueError('For batch/PowerShell scripts, specify cmd.exe /c or powershell.exe -File explicitly')
        entry = Path(executable).parent / 'node_modules' / '@openai' / 'codex' / 'bin' / 'codex.js'
        node = shutil.which('node.exe') or shutil.which('node')
        if not entry.is_file() or not node:
            raise ValueError('Cannot resolve Codex npm shim; install Node.js and @openai/codex or configure an absolute codex.exe path')
        return [node, str(entry), *args[1:]]
    return [executable, *args[1:]]


def windows_path(value: str) -> bool:
    return bool(re.match(r'^[A-Za-z]:[\\/]', value) or value.startswith('\\\\'))


def project_identity(value: str) -> str:
    if not value:
        return ''
    return ntpath.normcase(ntpath.normpath(value)) if windows_path(value) else str(Path(value).expanduser().resolve())


def project_label(value: str) -> str:
    return ntpath.basename(ntpath.normpath(value)) if windows_path(value) else Path(value).name
