"""Atomic Windows Job Object containment for heavy-job children."""

import os
from pathlib import Path
import subprocess
from typing import BinaryIO


def _windows_child(command: str | list[str], *, cwd: Path | str | None = None,
                   env: dict[str, str] | None = None, shell: bool = False,
                   output: BinaryIO | None = None) -> int:
    """Associate the kill-on-close job atomically with process creation."""
    import ctypes as c
    from ctypes import wintypes as w

    class Basic(c.Structure):
        _fields_ = [("user", c.c_longlong), ("job", c.c_longlong), ("flags", w.DWORD),
                    ("min", c.c_size_t), ("max", c.c_size_t), ("active", w.DWORD),
                    ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

    class Extended(c.Structure):
        _fields_ = [("basic", Basic), ("io", c.c_ulonglong * 6),
                    ("process_memory", c.c_size_t), ("job_memory", c.c_size_t),
                    ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]

    class Startup(c.Structure):
        _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR),
                    ("title", w.LPWSTR), ("x", w.DWORD), ("y", w.DWORD),
                    ("xs", w.DWORD), ("ys", w.DWORD), ("xc", w.DWORD),
                    ("yc", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
                    ("show", w.WORD), ("reserved_size", w.WORD), ("reserved2", c.c_void_p),
                    ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE)]

    class Process(c.Structure):
        _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE),
                    ("pid", w.DWORD), ("tid", w.DWORD)]

    class StartupEx(c.Structure):
        _fields_ = [("startup", Startup), ("attributes", c.c_void_p)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": ([c.c_void_p, w.LPCWSTR], w.HANDLE),
        "SetInformationJobObject": ([w.HANDLE, c.c_int, c.c_void_p, w.DWORD], w.BOOL),
        "InitializeProcThreadAttributeList": ([c.c_void_p, w.DWORD, w.DWORD, c.POINTER(c.c_size_t)], w.BOOL),
        "UpdateProcThreadAttribute": ([c.c_void_p, w.DWORD, c.c_size_t, c.c_void_p,
                                       c.c_size_t, c.c_void_p, c.c_void_p], w.BOOL),
        "DeleteProcThreadAttributeList": ([c.c_void_p], None),
        "CreateProcessW": ([w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p, w.BOOL,
                            w.DWORD, c.c_void_p, w.LPCWSTR, c.POINTER(StartupEx), c.POINTER(Process)], w.BOOL),
        "ResumeThread": ([w.HANDLE], w.DWORD),
        "WaitForSingleObject": ([w.HANDLE, w.DWORD], w.DWORD),
        "GetExitCodeProcess": ([w.HANDLE, c.POINTER(w.DWORD)], w.BOOL),
        "TerminateProcess": ([w.HANDLE, w.UINT], w.BOOL),
        "CloseHandle": ([w.HANDLE], w.BOOL),
        "GetStdHandle": ([w.DWORD], w.HANDLE),
    }
    for name, (args, result) in signatures.items():
        fn = getattr(kernel, name)
        fn.argtypes, fn.restype = args, result
    job = kernel.CreateJobObjectW(None, None)
    info = Extended()
    info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    process = Process()
    inherited_output = None
    attributes = None
    attributes_initialized = False
    try:
        if not job or not kernel.SetInformationJobObject(job, 9, c.byref(info), c.sizeof(info)):
            raise OSError(f"containment unavailable; not acceptance-grade: {c.WinError(c.get_last_error())}")
        size = c.c_size_t()
        kernel.InitializeProcThreadAttributeList(None, 1, 0, c.byref(size))
        if not size.value:
            raise OSError(f"containment attributes unavailable; not acceptance-grade: {c.WinError(c.get_last_error())}")
        attributes = c.create_string_buffer(size.value)
        if not kernel.InitializeProcThreadAttributeList(attributes, 1, 0, c.byref(size)):
            raise OSError(f"containment initialization failed; not acceptance-grade: {c.WinError(c.get_last_error())}")
        attributes_initialized = True
        jobs = (w.HANDLE * 1)(job)
        # PROC_THREAD_ATTRIBUTE_JOB_LIST binds membership inside CreateProcessW.
        if not kernel.UpdateProcThreadAttribute(attributes, 0, 0x2000d, jobs, c.sizeof(jobs), None, None):
            raise OSError(f"containment job-list failed; not acceptance-grade: {c.WinError(c.get_last_error())}")
        startup_ex = StartupEx()
        startup_ex.attributes = c.cast(attributes, c.c_void_p)
        startup = startup_ex.startup
        startup.cb = c.sizeof(startup_ex)
        startup.flags = 0x100  # STARTF_USESTDHANDLES
        startup.stdin, startup.stdout, startup.stderr = (kernel.GetStdHandle(n & 0xffffffff) for n in (-10, -11, -12))
        if output is not None:
            import msvcrt
            startup.stdout = startup.stderr = msvcrt.get_osfhandle(output.fileno())
            os.set_handle_inheritable(startup.stdout, True)
            inherited_output = startup.stdout
        line = command if isinstance(command, str) else subprocess.list2cmdline(command)
        if shell:
            line = f'{subprocess.list2cmdline([os.environ.get("COMSPEC", "cmd.exe")])} /d /s /c "{line}"'
        block = c.create_unicode_buffer("\0".join(f"{k}={v}" for k, v in sorted((env or os.environ).items())) + "\0\0")
        if not kernel.CreateProcessW(None, c.create_unicode_buffer(line), None, None, True,
                                     0x80404, block, str(cwd) if cwd else None,  # extended startup, Unicode, suspended
                                     c.byref(startup_ex), c.byref(process)):
            raise OSError(f"contained process creation failed; not acceptance-grade: {c.WinError(c.get_last_error())}")
        if kernel.ResumeThread(process.thread) == 0xffffffff:
            raise c.WinError(c.get_last_error())
        while True:
            state = kernel.WaitForSingleObject(process.process, 100)
            if state == 0:
                break
            if state != 258:
                raise c.WinError(c.get_last_error())
        code = w.DWORD()
        if not kernel.GetExitCodeProcess(process.process, c.byref(code)):
            raise c.WinError(c.get_last_error())
        return code.value
    finally:
        if inherited_output is not None:
            os.set_handle_inheritable(inherited_output, False)
        if process.process:
            kernel.TerminateProcess(process.process, 130)
        if job:
            kernel.CloseHandle(job)
        for handle in (process.thread, process.process):
            if handle:
                kernel.CloseHandle(handle)
        if attributes_initialized:
            kernel.DeleteProcThreadAttributeList(attributes)


