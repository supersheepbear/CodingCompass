"""Temporary permission rules for --yolo workers, restored on runner exit."""
from __future__ import annotations
from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, BinaryIO, Iterator, TypedDict
from platform_process import LinuxTaskProcess


class _RecoveryRecord(TypedDict):
    path: str
    original: str | None
    temporary: str
    remove_directory: bool


@contextmanager
def worker_process(cmd: list[str], cwd: Path, env: dict[str, str], stderr_file: Path,
                   guard: CommandCodeGuard | None, *, tree: bool = False, stdin_file: Path | None = None) -> Iterator[subprocess.Popen[str]]:
    """Launch with guard leases and wait for process exit before releasing them."""
    with ExitStack() as stack:
        err_f = stack.enter_context(open(stderr_file, 'a', encoding='utf-8', errors='replace'))
        in_f = stack.enter_context(open(stdin_file, 'rb')) if stdin_file is not None else subprocess.DEVNULL
        proc = None
        try:
            options = stack.enter_context(guard.worker_process_options()) if guard and guard.active else {}
            launcher = LinuxTaskProcess if tree and sys.platform.startswith('linux') else subprocess.Popen
            proc = launcher(cmd, cwd=str(cwd), stdin=in_f, stdout=subprocess.PIPE,
                            stderr=err_f, text=True, encoding='utf-8', errors='replace', env=env, **options)
            if guard and guard.active:
                for owner in guard.owners.values():
                    owner._record(owner.worker_holder, proc.pid)
            yield proc
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                if proc.stdout:
                    proc.stdout.close()


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write(path: Path, content: bytes | None) -> None:
    """Replace whole files, including journals, and verify before proceeding."""
    if content is None:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        name = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                name = stream.name
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            if name is not None:
                Path(name).unlink(missing_ok=True)
    if _read(path) != content:
        raise OSError(f'Command Code guard write verification failed: {path}')


class _Ownership:
    """OS ownership survives threads and is released by the OS on process death.

    Never unlink lock files: waiters must continue locking the same inode.
    State lives outside the worktree, whose settings directory may be removed.
    """
    journal: Path
    stream: BinaryIO
    lease: BinaryIO | None
    lease_path: Path

    def __init__(self, path: Path, run_id: str = 'unknown') -> None:
        key = hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
        root = Path(tempfile.gettempdir()) / 'agy-commandcode-guard'
        root.mkdir(parents=True, exist_ok=True)
        self.journal = root / (key + '.json')
        self.lease_path = root / (key + '.worker')
        self.lease = None
        self.path, self.run_id = path, run_id
        self.holder = root / (key + '.holder.json')
        self.worker_holder = root / (key + '.worker.holder.json')
        self.wait_sec = float(os.environ.get('AGY_COMMANDCODE_GUARD_WAIT_SEC', '300'))
        if not 0 <= self.wait_sec < float('inf'):
            raise ValueError('AGY_COMMANDCODE_GUARD_WAIT_SEC 必须是有限的非负秒数')
        self.stream = (root / (key + '.lock')).open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                if self.stream.tell() == 0:
                    self.stream.write(b'\0')
                    self.stream.flush()
            start, report = time.monotonic(), 0.0
            while True:
                try:
                    if os.name == 'nt':
                        self.stream.seek(0)
                        msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    report = self._waiting(self.holder, start, report)
            self._record(self.holder)
            self.wait_for_workers()
        except BaseException:
            self.close()
            raise

    def wait_for_workers(self) -> None:
        """Inherited leases stay locked after runner death until the worker exits."""
        if self.lease is not None:
            self.lease.close()
            self.lease = None
        start, report = time.monotonic(), 0.0
        while True:
            try:
                self.lease = self._open_lease()
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                report = self._waiting(self.worker_holder, start, report)
            else:
                self._record(self.worker_holder)
                return

    def _record(self, path: Path, pid: int | None = None) -> None:
        _write(path, json.dumps({'run_id': self.run_id, 'pid': pid or os.getpid()}).encode())

    def _waiting(self, holder_path: Path, start: float, report: float) -> float:
        waited = time.monotonic() - start
        try:
            holder = json.loads(holder_path.read_bytes())
        except (OSError, ValueError):
            holder = {'run_id': '未知', 'pid': '未知'}
        message = (f"等待 {self.path}（{holder_path}）；持有者运行 {holder['run_id']}，"
                   f"pid {holder['pid']}；已等待 {waited:.1f} 秒")
        if waited >= report:
            print(message, file=sys.stderr, flush=True)
            report = waited + 30
        if waited >= self.wait_sec:
            raise TimeoutError(f'{message}；等待超时，请使用另一个工作目录（worktree）')
        time.sleep(min(0.05, self.wait_sec - waited))
        return report

    def _open_lease(self) -> BinaryIO:
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            import msvcrt
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            create.restype = wintypes.HANDLE
            # No sharing: inherited handles keep the same exclusive open alive.
            handle = create(str(self.lease_path), 0xC0000000, 0, None, 4, 0, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            return os.fdopen(msvcrt.open_osfhandle(handle, os.O_BINARY), 'r+b')
        import fcntl
        lease = self.lease_path.open('a+b')
        try:
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lease
        except BaseException:
            lease.close()
            raise

    def close(self) -> None:
        if self.lease is not None:
            self.lease.close()
            self.lease = None
        self.stream.close()


def worker_permissions() -> dict[str, str | list[str]]:
    """Project rules: --yolo permits tools while explicit denies still apply."""
    commands = ('python *', 'py *', 'git status*', 'git diff*', 'git log*',
                'git show*', 'gh issue view*', 'rg *', 'ls *', 'cat *')
    forbidden = ('git push*', 'git reset --hard*', 'git clean*',
                 'git branch -D*', 'git commit*', 'git add*', 'rm -rf*',
                 'rm *', 'del *', 'Remove-Item*', 'rmdir*', 'curl*', 'wget*',
                 'Invoke-WebRequest*', 'iwr*', 'git checkout -- *', 'gh pr merge*')
    return {
        'defaultMode': 'dont-ask',
        'allow': [f'{tool}(/**)' for tool in ('Read', 'Edit', 'Write')]
                 + [f'Shell({command})' for command in commands],
        'deny': [f'Shell({command})' for command in forbidden]
                + [f'{tool}(../**)' for tool in ('Edit', 'Write')],
    }


class CommandCodeGuard:
    settings: Path
    exclude: Path
    active: bool
    had_directory: bool
    owners: dict[Path, _Ownership]
    originals: dict[Path, bytes | None]
    temporary: dict[Path, bytes]

    def __init__(self, cwd: Path, run_dir: Path) -> None:
        self.settings = (cwd / '.commandcode' / 'settings.local.json').resolve()
        proc = subprocess.run(['git', 'rev-parse', '--git-path', 'info/exclude'], cwd=cwd,
                              check=True, capture_output=True, text=True)
        self.exclude = (cwd / proc.stdout.strip()).resolve()
        self.active = False
        self.owners = {}
        try:
            # The shared ignore rule persists; only its read/modify/write is locked.
            exclude_owner = _Ownership(self.exclude, run_dir.name)
            try:
                self._restore(self.exclude, exclude_owner)
                old = _read(self.exclude) or b''
                if b'.commandcode/' not in old.splitlines():
                    _write(self.exclude, old + (b'\n' if old and not old.endswith(b'\n') else b'')
                           + b'.commandcode/\n')
            finally:
                exclude_owner.close()
            self.owners[self.settings] = _Ownership(self.settings, run_dir.name)
            for path, owner in self.owners.items():
                self._restore(path, owner)
            self.had_directory = self.settings.parent.exists()
            self.originals = {path: _read(path) for path in self.owners}
            original = self.originals[self.settings]
            if original is not None:
                _write(run_dir / 'commandcode-settings.backup.json', original)
            self.temporary = {
                self.settings: json.dumps({'permissions': worker_permissions()}, indent=2).encode('utf-8'),
            }
            self.active = True
            for path, owner in self.owners.items():
                original = self.originals[path]
                record: _RecoveryRecord = {'path': str(path),
                          'original': original.hex() if original is not None else None,
                          'temporary': self.temporary[path].hex(),
                          'remove_directory': path == self.settings and not self.had_directory}
                _write(owner.journal, json.dumps(record).encode('utf-8'))
                _write(path, self.temporary[path])
        except BaseException:
            if self.active:
                self.cleanup()
            else:
                self._release()
            raise

    def _release(self) -> None:
        for owner in reversed(list(self.owners.values())):
            owner.close()
        self.owners.clear()

    @staticmethod
    def _restore(path: Path, owner: _Ownership) -> None:
        data = _read(owner.journal)
        if data is None:
            return
        record: _RecoveryRecord = json.loads(data)
        if os.path.normcase(record['path']) != os.path.normcase(str(path)):
            raise RuntimeError(f'Command Code guard journal path mismatch: {owner.journal}')
        original = bytes.fromhex(record['original']) if record['original'] is not None else None
        temporary = bytes.fromhex(record['temporary'])
        current = _read(path)
        if current not in (None, original, temporary):
            raise RuntimeError(f'Command Code guard preserved unexpected edit: {path}; '
                               f'original retained in {owner.journal}')
        if current != original:
            _write(path, original)
        if record['remove_directory'] and path.parent.exists():
            try:
                path.parent.rmdir()
            except OSError as error:
                if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
        owner.journal.unlink()

    @contextmanager
    def worker_process_options(self) -> Iterator[dict[str, Any]]:
        """Pass only worker leases, never runner ownership locks, to the CLI."""
        descriptors = [owner.lease.fileno() for owner in self.owners.values()
                       if owner.lease is not None]
        try:
            if os.name == 'nt':
                import msvcrt
                handles = [msvcrt.get_osfhandle(fd) for fd in descriptors]
                for handle in handles:
                    os.set_handle_inheritable(handle, True)
                startup = subprocess.STARTUPINFO()
                startup.lpAttributeList = {'handle_list': handles}
                yield {'startupinfo': startup, 'close_fds': True}
            else:
                yield {'pass_fds': tuple(descriptors)}
        finally:
            if os.name == 'nt':
                for fd in descriptors:
                    os.set_handle_inheritable(msvcrt.get_osfhandle(fd), False)

    @contextmanager
    def original_settings_for_commit(self) -> Iterator[None]:
        """Hide temporary rules from Git while the worker process is stopped."""
        for owner in self.owners.values():
            owner.wait_for_workers()
        temporary = self.temporary[self.settings]
        if _read(self.settings) != temporary:
            raise RuntimeError(f'Command Code guard settings changed: {self.settings}')
        try:
            original = self.originals[self.settings]
            _write(self.settings, original)
            yield
        finally:
            if _read(self.settings) not in (None, original, temporary):
                raise RuntimeError(f'Command Code guard preserved unexpected edit: {self.settings}')
            _write(self.settings, temporary)

    def cleanup(self) -> None:
        if not self.active:
            return
        errors: list[BaseException] = []
        try:
            for owner in self.owners.values():
                owner.wait_for_workers()
            for path, owner in self.owners.items():
                try:
                    self._restore(path, owner)
                except BaseException as error:
                    errors.append(error)
        finally:
            self.active = False
            self._release()
        if errors:
            raise errors[0]
