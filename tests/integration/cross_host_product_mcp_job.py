"""Process lifetime ownership for the controlled Windows MCP test runner."""

from __future__ import annotations

import os
import subprocess
import time
from ctypes import Structure, c_longlong, c_size_t
from ctypes.wintypes import DWORD

_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_BASIC_ACCOUNTING = 1
_EXTENDED_LIMIT = 9


class _BasicLimits(Structure):
    _fields_ = [
        ("process_time", c_longlong),
        ("job_time", c_longlong),
        ("flags", DWORD),
        ("min_working_set", c_size_t),
        ("max_working_set", c_size_t),
        ("active_process_limit", DWORD),
        ("affinity", c_size_t),
        ("priority_class", DWORD),
        ("scheduling_class", DWORD),
    ]


class _ExtendedLimits(Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io_counters", c_longlong * 6),
        ("memory_limits_and_peaks", c_size_t * 4),
    ]


class _Accounting(Structure):
    _fields_ = [
        ("times", c_longlong * 4),
        ("total_page_faults", DWORD),
        ("total_processes", DWORD),
        ("active_processes", DWORD),
        ("terminated_processes", DWORD),
    ]


class _WindowsJobApi:
    """Narrow adapter kept lazy so Linux can exercise the lifecycle offline."""

    def __init__(self):
        import _winapi
        import msvcrt
        from ctypes import WinDLL
        from ctypes.wintypes import BOOL, HANDLE, LPCWSTR, LPDWORD, LPVOID

        self.winapi, self.msvcrt = _winapi, msvcrt
        dll = WinDLL("kernel32", use_last_error=True)

        def bind(name, result, *arguments):
            fn = getattr(dll, name)
            fn.argtypes, fn.restype = arguments, result
            return fn

        self.create_job = bind("CreateJobObjectW", HANDLE, LPVOID, LPCWSTR)
        self.set_job = bind("SetInformationJobObject", BOOL, HANDLE, DWORD, LPVOID, DWORD)
        self.assign = bind("AssignProcessToJobObject", BOOL, HANDLE, HANDLE)
        self.resume_thread = bind("ResumeThread", DWORD, HANDLE)
        self.terminate_job = bind("TerminateJobObject", BOOL, HANDLE, DWORD)
        self.query_job = bind(
            "QueryInformationJobObject", BOOL, HANDLE, DWORD, LPVOID, DWORD, LPDWORD
        )

    def new_job(self):
        from ctypes import WinError, byref, get_last_error, sizeof

        job = self.create_job(None, None)
        if not job:
            raise WinError(get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.set_job(job, _EXTENDED_LIMIT, byref(limits), sizeof(limits)):
            error = WinError(get_last_error())
            self.close(job)
            raise error
        return job

    def start_suspended(self, argv, *, cwd, env):
        api = self.winapi
        si = subprocess.STARTUPINFO()
        with open(os.devnull, "r+b", buffering=0) as null:
            here = api.GetCurrentProcess()
            handle = api.DuplicateHandle(
                here,
                self.msvcrt.get_osfhandle(null.fileno()),
                here,
                0,
                True,
                api.DUPLICATE_SAME_ACCESS,
            )
            try:
                si.dwFlags |= subprocess.STARTF_USESTDHANDLES
                si.hStdInput = si.hStdOutput = si.hStdError = handle
                si.lpAttributeList = {"handle_list": [handle]}
                process, thread, pid, _ = api.CreateProcess(
                    argv[0],
                    subprocess.list2cmdline(argv),
                    None,
                    None,
                    True,
                    _CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW,
                    env,
                    str(cwd),
                    si,
                )
                return process, thread, pid
            finally:
                self.close(handle)

    def assign_to_job(self, job, process):
        from ctypes import WinError, get_last_error

        if not self.assign(job, process):
            raise WinError(get_last_error())

    def resume(self, thread):
        from ctypes import WinError, get_last_error

        if self.resume_thread(thread) == 0xFFFFFFFF:
            raise WinError(get_last_error())

    def poll(self, process):
        if self.winapi.WaitForSingleObject(process, 0) == self.winapi.WAIT_TIMEOUT:
            return None
        return self.winapi.GetExitCodeProcess(process)

    def abort_suspended(self, process):
        if self.poll(process) is None:
            self.winapi.TerminateProcess(process, 1)
        self.winapi.WaitForSingleObject(process, 10000)

    def empty_job(self, job):
        from ctypes import WinError, byref, get_last_error, sizeof

        if not self.terminate_job(job, 1):
            raise WinError(get_last_error())
        info = _Accounting()
        deadline = time.monotonic() + 10
        while True:
            if not self.query_job(job, _BASIC_ACCOUNTING, byref(info), sizeof(info), None):
                raise WinError(get_last_error())
            if info.active_processes == 0:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("LIVE_MCP_CLEANUP_FAILED: process job did not drain")
            time.sleep(0.05)

    def close(self, handle):
        self.winapi.CloseHandle(handle)


class _JobProcess:
    def __init__(self, api, job, process, pid):
        self.api, self.job, self.process, self.pid = api, job, process, pid

    def poll(self):
        return self.api.poll(self.process)

    def close(self):
        if self.job is None:
            return
        job, self.job = self.job, None
        try:
            self.api.empty_job(job)
        finally:
            try:
                self.api.close(job)
            finally:
                self.api.close(self.process)


def _launch_in_job(api, argv, *, cwd, env):
    job = api.new_job()
    process = thread = None
    assigned = False
    try:
        process, thread, pid = api.start_suspended(argv, cwd=cwd, env=env)
        api.assign_to_job(job, process)
        assigned = True
        api.resume(thread)
        return _JobProcess(api, job, process, pid)
    except BaseException:
        try:
            if process is not None:
                if assigned:
                    api.empty_job(job)
                else:
                    api.abort_suspended(process)
        finally:
            try:
                api.close(job)
            finally:
                if process is not None:
                    api.close(process)
        raise
    finally:
        if thread is not None:
            api.close(thread)


class _OfflineProcess:
    def __init__(self, process):
        self.process, self.pid = process, process.pid

    def poll(self):
        return self.process.poll()

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)


def launch_managed_mcp(argv, *, cwd, env):
    if os.name == "nt":
        return _launch_in_job(_WindowsJobApi(), argv, cwd=cwd, env=env)
    return _OfflineProcess(
        subprocess.Popen(
            argv, cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    )
