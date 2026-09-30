"""Read-only terminal transport. Raw bytes never pass through task event JSON.

One bounded buffer per observed process; clients cannot write keys. PTYs keep a
fixed 120x32 grid so spectators never fight over the process terminal dimensions.
"""
from collections import OrderedDict
import base64
import os
import threading
from uuid import uuid4


class TerminalHub:
    def __init__(self, per_task=1024*1024, total=16*1024*1024):
        self.per_task, self.total = per_task, total
        self._channels = OrderedDict()
        self._lock = threading.RLock()

    def begin(self, task_id, *, kind='pty', pid=None):
        with self._lock:
            self._channels[task_id] = dict(data=bytearray(), start=0, end=0,
                epoch=uuid4().hex, kind=kind, pid=pid, closed=False)
            while len(self._channels) > 128:
                self._channels.popitem(last=False)

    def append(self, task_id, data):
        if not data:
            return
        if isinstance(data, str):
            data = data.encode('utf-8', errors='replace')
        with self._lock:
            if task_id not in self._channels:
                self.begin(task_id, kind='output')
            ch = self._channels[task_id]
            ch['data'].extend(data[-self.per_task:])
            ch['end'] += len(data)
            del ch['data'][:max(0, len(ch['data']) - self.per_task)]
            ch['start'] = ch['end'] - len(ch['data'])
            self._channels.move_to_end(task_id)
            used = sum(len(item['data']) for item in self._channels.values())
            for key, item in self._channels.items():
                if used <= self.total:
                    break
                drop = min(len(item['data']), used-self.total)
                del item['data'][:drop]
                item['start'] += drop
                used -= drop

    def finish(self, task_id):
        with self._lock:
            if task_id in self._channels:
                self._channels[task_id]['closed'] = True

    def read(self, task_id, cursor=0, epoch=''):
        with self._lock:
            ch = self._channels.get(task_id)
            if not ch:
                return dict(available=False, reason='该进程没有终端采集；已结束的历史日志不能还原实时终端。')
            reset = bool(epoch and epoch != ch['epoch'])
            if reset:
                cursor = 0
            gap = cursor < ch['start'] or cursor > ch['end']
            cursor = max(ch['start'], min(cursor, ch['end']))
            chunk = bytes(ch['data'][cursor-ch['start']:cursor-ch['start']+65536])
            return dict(available=True, kind=ch['kind'], pid=ch['pid'], epoch=ch['epoch'],
                        cursor=cursor+len(chunk), end=ch['end'], gap=gap, reset=reset,
                        closed=ch['closed'], cols=120, rows=32,
                        data=base64.b64encode(chunk).decode('ascii'))


terminal_hub = TerminalHub()


def spawn_pty(command, *, cwd, env):
    """POSIX child with a controlling terminal, no reader dependent on a browser."""
    import fcntl
    import pty
    import struct
    import termios
    pid, master = pty.fork()
    if pid == 0:
        try:
            if cwd:
                os.chdir(cwd)
            os.execvpe('/bin/sh', ['/bin/sh', '-lc', command], {**env, 'TERM':'xterm-256color', 'COLORTERM':'truecolor'})
        except BaseException:
            os._exit(126)
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack('HHHH',32,120,0,0))
    return pid, master


def drain_pty(pid, master, on_bytes):
    """Read bounded chunks, including output with no newline. Reap child on exit."""
    try:
        while True:
            try:
                data = os.read(master, 16384)
            except OSError:
                break
            if not data:
                break
            on_bytes(data)
            # Answer cursor/device queries locally; spectators never send keys.
            if b'\x1b[6n' in data:
                os.write(master, b'\x1b[1;1R')
            if b'\x1b[c' in data or b'\x1b[0c' in data:
                os.write(master, b'\x1b[?1;2c')
    finally:
        os.close(master)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


def iter_pipe_output(stream, task_id, pid=None, encoding="utf-8"):
    """Tee raw pipe bytes before newline parsing; never wait for a newline to view."""
    import codecs
    terminal_hub.begin(task_id, kind='output', pid=pid)
    decoder = codecs.getincrementaldecoder(encoding)(errors='replace')
    pending = ''
    try:
        while True:
            chunk = os.read(stream.fileno(), 16384)
            if not chunk:
                break
            decoded = decoder.decode(chunk)
            terminal_hub.append(task_id, decoded)
            pending += decoded
            while '\n' in pending:
                line, pending = pending.split('\n', 1)
                yield line + '\n'
            if len(pending) > 32768:
                yield pending[:32768]
                pending = pending[32768:]
        tail = decoder.decode(b'', final=True)
        terminal_hub.append(task_id, tail)
        pending += tail
        if pending:
            yield pending
    finally:
        stream.close()
        terminal_hub.finish(task_id)


def windows_terminal_available():
    if os.name != 'nt':
        return False
    try:
        from winpty import PtyProcess
        return True
    except (ImportError, OSError):
        return False


def spawn_windows_terminal(argv, *, cwd, env):
    from winpty import PtyProcess
    # String '0' avoids pywinpty's falsy backend=0 fallback to environment.
    return PtyProcess.spawn(argv, cwd=cwd, env=env, dimensions=(32, 120), backend='0')


def drain_windows_terminal(process, on_bytes):
    try:
        while True:
            try:
                data = process.read(16384)
            except EOFError:
                break
            if data:
                on_bytes(data.encode('utf-8', errors='replace'))
        return process.wait()
    finally:
        # PtyProcess.isalive()/wait() mark closed before closing their sockets.
        # Explicitly release these handles (pywinpty 3.0.5).
        for name in ('fileobj', '_server'):
            handle = getattr(process, name, None)
            if handle is not None:
                handle.close()
        process.close(force=True)
