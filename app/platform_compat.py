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


def windows_process_argv(command, *, env=None) -> list[str]:
    """Resolve npm's Codex shim without cmd.exe expanding %, !, & or quoting."""
    args = split_windows_command(command) if isinstance(command, str) else list(command)
    if not args:
        raise ValueError('command is required')
    explicit_shell = ntpath.basename(args[0]).lower() in {'cmd', 'cmd.exe', 'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe'}
    if not explicit_shell and any(arg in {'|','||','&&','>','>>','<','&'} for arg in args):
        raise ValueError('Windows native commands use argv; run shell scripts explicitly with powershell.exe or cmd.exe')
    def find(executable):
        return shutil.which(executable, path=env.get('PATH')) if env is not None else shutil.which(executable)

    executable = find(args[0]) or args[0]
    suffix = ntpath.splitext(executable)[1].lower()
    if suffix in {'.cmd', '.bat', '.ps1'}:
        if ntpath.basename(executable).lower() not in {'codex.cmd','codex.bat','codex.ps1'}:
            raise ValueError('For batch/PowerShell scripts, specify cmd.exe /c or powershell.exe -File explicitly')
        entry = Path(executable).parent / 'node_modules' / '@openai' / 'codex' / 'bin' / 'codex.js'
        sibling_node = Path(executable).with_name('node.exe')
        node = str(sibling_node) if sibling_node.is_file() else find('node.exe') or find('node')
        if not entry.is_file() or not node:
            raise ValueError('Cannot resolve Codex npm shim; install Node.js and @openai/codex or configure an absolute codex.exe path')
        return [node, str(entry), *args[1:]]
    return [executable, *args[1:]]


def attach_windows_shutdown_job():
    """Keep native CLI descendants tied to the lifetime of the service."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong),
                    ('flags', wintypes.DWORD), ('min_working_set', ctypes.c_size_t),
                    ('max_working_set', ctypes.c_size_t), ('active_processes', wintypes.DWORD),
                    ('affinity', ctypes.c_size_t), ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [('basic', BasicLimits), ('io_counters', ctypes.c_ulonglong * 6),
                    ('memory_limits', ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error
    # This job has one non-inheritable handle. The OS closes it on service exit.


def windows_path(value: str) -> bool:
    return bool(re.match(r'^[A-Za-z]:[\\/]', value) or value.startswith('\\\\'))


def project_identity(value: str) -> str:
    if not value:
        return ''
    return ntpath.normcase(ntpath.normpath(value)) if windows_path(value) else str(Path(value).expanduser().resolve())


def project_label(value: str) -> str:
    return ntpath.basename(ntpath.normpath(value)) if windows_path(value) else Path(value).name
