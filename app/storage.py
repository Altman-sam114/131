"""On-demand bounded disk inventory and recoverable generated-directory cleanup."""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from uuid import uuid4

CACHE_NAMES = {'node_modules', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.next', '.nuxt'}


class StorageManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.plans = {}

    def scan(self, root, *, allow_cleanup=False):
        root = Path(root).expanduser().resolve()
        if not root.is_dir():
            raise ValueError('该目录不在本机或已不存在')
        started = time.monotonic()
        total = allocated = files = skipped = errors = 0
        buckets, candidates = {}, {}
        stack = [(root, '', '')]
        partial = False
        while stack:
            folder, bucket, candidate = stack.pop()
            if time.monotonic() - started > 8 or files > 200000:
                partial = True
                break
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if time.monotonic() - started > 8 or files > 200000:
                            partial = True
                            break
                        if entry.is_symlink():
                            skipped += 1
                            continue
                        top = bucket or entry.name
                        child_candidate = candidate
                        if entry.is_dir(follow_symlinks=False):
                            if allow_cleanup and not candidate and entry.name in CACHE_NAMES and '.git' not in Path(entry.path).parts:
                                child_candidate = entry.path
                                st = entry.stat(follow_symlinks=False)
                                candidates[entry.path] = {'path': entry.path, 'bytes': 0, 'identity': (st.st_dev, st.st_ino, st.st_mtime_ns)}
                            stack.append((Path(entry.path), top, child_candidate))
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            size = st.st_size
                            total += size
                            allocated += getattr(st, 'st_blocks', (size + 511) // 512) * 512
                            files += 1
                            buckets[top] = buckets.get(top, 0) + size
                            if candidate:
                                candidates[candidate]['bytes'] += size
            except OSError:
                skipped += 1
                errors += 1
        usage = shutil.disk_usage(root)
        plan_id = str(uuid4())
        # Incomplete scans offer no cleanup plan; all destructive actions need a fresh inventory.
        usable = candidates if not partial and not errors else {}
        with self.lock:
            self.plans = dict(list((k, v) for k, v in self.plans.items() if v['expires'] > time.time())[-9:])
            self.plans[plan_id] = {'root': root, 'candidates': usable, 'expires': time.time() + 600}
        return {'path': str(root), 'bytes': total, 'allocated_bytes': allocated, 'files': files,
                'partial': partial, 'skipped': skipped, 'scanned_at': time.time(), 'duration': round(time.monotonic() - started, 2),
                'disk': {'total': usage.total, 'used': usage.used, 'free': usage.free},
                'buckets': [{'name': k, 'bytes': v} for k, v in sorted(buckets.items(), key=lambda x: -x[1])[:24]],
                'candidates': [{'path': v['path'], 'bytes': v['bytes']} for v in usable.values()],
                'plan_id': plan_id, 'trash_available': bool(shutil.which('trash'))}

    def trash(self, plan_id, paths, *, active_paths=()):
        if not isinstance(paths, list) or not paths or len(paths) > 100:
            raise ValueError('请选择 1–100 个已扫描的缓存目录')
        with self.lock:
            plan = self.plans.get(plan_id)
            if not plan or plan['expires'] < time.time():
                raise ValueError('扫描结果已过期，请重新扫描')
            root = plan['root']
            for active in active_paths:
                path = Path(active).expanduser().resolve()
                if path.is_relative_to(root) or root.is_relative_to(path):
                    raise ValueError('此项目有工作台任务运行，请先停止任务再整理空间')
            command = shutil.which('trash')
            if not command:
                raise ValueError('此系统未安装 trash；为保证可恢复，不执行删除')
            checked = []
            for value in dict.fromkeys(paths):
                item = plan['candidates'].get(value)
                if not item:
                    raise ValueError('只能整理当前扫描列出的缓存目录')
                path = Path(value)
                if path.is_symlink() or path.resolve() != path or not path.is_relative_to(root) or path == root:
                    raise ValueError('目录路径已变化，请重新扫描')
                st = path.stat()
                if (st.st_dev, st.st_ino, st.st_mtime_ns) != tuple(item['identity']):
                    raise ValueError('缓存目录已变化，请重新扫描')
                # Protect tracked files, including a cache-looking directory committed by mistake.
                git_root = subprocess.run(['git', '-C', str(root), 'rev-parse', '--show-toplevel'], capture_output=True, text=True, timeout=3)
                if git_root.returncode == 0:
                    repo = Path(git_root.stdout.strip()).resolve()
                    tracked = subprocess.run(['git', '-C', str(repo), 'ls-files', '--', str(path.relative_to(repo))], capture_output=True, timeout=5)
                    if tracked.returncode or tracked.stdout:
                        raise ValueError('目录包含 Git 跟踪文件，已禁止整理')
                checked.append(path)
            moved = []
            for path in checked:
                try:
                    subprocess.run([command, str(path)], check=True, capture_output=True, timeout=30)
                    moved.append(str(path))
                    plan['candidates'].pop(str(path), None)
                except (subprocess.SubprocessError, OSError):
                    return {'moved': moved, 'error': f'无法移入回收站：{path}；已移动项可在系统回收站恢复'}
            return {'moved': moved, 'message': '已移入系统回收站；清空系统回收站前，磁盘空闲空间通常不会增加'}
