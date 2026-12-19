"""Verify Windows-job lifecycle offline, plus a benign native Windows process-tree test."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

from tests.integration.cross_host_product_mcp_job import _launch_in_job, launch_managed_mcp


def _fake_api(*, fail_at=None):
    events = []

    def record(action, return_value=None):
        def invoke(*args, **kwargs):
            events.append((action, *args))
            if action == fail_at:
                raise OSError(action)
            return return_value

        return invoke

    return events, SimpleNamespace(
        new_job=record("new_job", "job"),
        start_suspended=record("start", ("process", "thread", 12)),
        assign_to_job=record("assign"),
        resume=record("resume"),
        poll=record("poll", 0),
        empty_job=record("drain"),
        abort_suspended=record("abort"),
        close=record("close"),
    )


def test_cleanup_drains_owned_tree_after_launcher_exits():
    events, api = _fake_api()
    process = _launch_in_job(api, ["python"], cwd="case", env={})
    assert process.poll() == 0
    process.close()
    process.close()
    assert events == [
        ("new_job",),
        ("start", ["python"]),
        ("assign", "job", "process"),
        ("resume", "thread"),
        ("close", "thread"),
        ("poll", "process"),
        ("drain", "job"),
        ("close", "job"),
        ("close", "process"),
    ]


@pytest.mark.parametrize(("failure", "cleanup"), [("assign", "abort"), ("resume", "drain")])
def test_launch_failure_closes_handles_and_never_runs_unassigned(failure, cleanup):
    events, api = _fake_api(fail_at=failure)
    with pytest.raises(OSError, match=failure):
        _launch_in_job(api, ["python"], cwd="case", env={})
    assert cleanup in [event[0] for event in events]
    assert events[-3:] == [("close", "job"), ("close", "process"), ("close", "thread")]
    if failure == "assign":
        assert ("resume", "thread") not in events


def test_failed_drain_closes_job_for_os_fallback():
    events, api = _fake_api(fail_at="drain")
    process = _launch_in_job(api, ["python"], cwd="case", env={})
    with pytest.raises(OSError, match="drain"):
        process.close()
    assert events[-2:] == [("close", "job"), ("close", "process")]


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows job objects")
def test_native_job_drains_descendant_after_launcher_exits(tmp_path):
    import _winapi
    import time
    from ctypes import WinDLL
    from ctypes.wintypes import BOOL, DWORD, HANDLE

    child_path = tmp_path / "child.pid"
    child = "import time; time.sleep(60)"
    launcher = (
        "import pathlib, subprocess, sys;"
        f"c=subprocess.Popen([sys.executable,'-c',{child!r}]);"
        f"pathlib.Path({str(child_path)!r}).write_text(str(c.pid))"
    )
    process = launch_managed_mcp(
        [sys.executable, "-c", launcher], cwd=tmp_path, env=dict(os.environ)
    )
    child_handle = None
    try:
        deadline = time.monotonic() + 15
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process.poll() == 0
        open_process = WinDLL("kernel32", use_last_error=True).OpenProcess
        open_process.argtypes = DWORD, BOOL, DWORD
        open_process.restype = HANDLE
        child_handle = open_process(0x00100000, False, int(child_path.read_text()))
        assert child_handle
        assert _winapi.WaitForSingleObject(child_handle, 0) == _winapi.WAIT_TIMEOUT
        process.close()
        assert _winapi.WaitForSingleObject(child_handle, 5000) == _winapi.WAIT_OBJECT_0
    finally:
        process.close()
        if child_handle:
            _winapi.CloseHandle(child_handle)
