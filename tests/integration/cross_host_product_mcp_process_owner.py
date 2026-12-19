"""Windows Managed MCP 进程身份边界。

Windows venv 的 python.exe 可能是启动器，而实际监听 MCP 的解释器是直接子进程。
所有进程归属证据来自操作系统，readiness 里的 PID 只作为待核验的声明。
"""

from __future__ import annotations

import json
import ntpath
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_MCP_MODULE = "tests.integration.cross_host_product_live_composition"


@dataclass(frozen=True)
class ManagedMcpOsIdentity:
    """冻结由操作系统核验的启动器与实际 MCP 解释器身份。"""

    launcher_pid: int
    launcher_created_at: str
    server_pid: int
    server_created_at: str
    server_parent_pid: int
    server_command_line: str


def _running_windows() -> bool:
    """隔离平台判断，以便离线测试不改变全局 os.name。"""

    return os.name == "nt"


def _windows_process_info(pid: int) -> dict | None:
    """仅查询 Windows 内核进程清单，不读取 MCP 自报的身份字段。"""

    if not _running_windows() or type(pid) is not int or not 0 < pid <= 2147483647:
        raise ValueError("LIVE_MCP_PROVENANCE_INVALID: Windows process identity unavailable")
    script = """$ErrorActionPreference='Stop'
$p=Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $env:DSP_INSPECT_PROCESS_ID)
if ($null -eq $p) { exit 2 }
@{
 pid=[int]$p.ProcessId
 parent_pid=[int]$p.ParentProcessId
 name=[string]$p.Name
 command_line=[string]$p.CommandLine
 created_at=$p.CreationDate.ToUniversalTime().ToString('o')
} | ConvertTo-Json -Compress
"""
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            env={**os.environ, "DSP_INSPECT_PROCESS_ID": str(pid)},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if completed.returncode == 2:
            return None
        if completed.returncode != 0:
            raise ValueError("Windows OS process query failed")
        value = json.loads(completed.stdout)
        if not isinstance(value, dict):
            raise ValueError("invalid Windows process record")
        return value
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise ValueError("LIVE_MCP_PROVENANCE_INVALID: OS process query failed") from exc


def _checked_record(value: dict | None, pid: int) -> dict:
    """拒绝缺字段、复用 PID 或创建时间无法核验的操作系统记录。"""

    if (
        not isinstance(value, dict)
        or type(value.get("pid")) is not int
        or value["pid"] != pid
        or type(value.get("parent_pid")) is not int
        or not isinstance(value.get("created_at"), str)
        or not isinstance(value.get("command_line"), str)
        or not isinstance(value.get("name"), str)
    ):
        raise ValueError("LIVE_MCP_PROVENANCE_INVALID: incomplete OS process identity")
    try:
        created = datetime.fromisoformat(value["created_at"])
        if created.tzinfo is None:
            raise ValueError("timezone missing")
    except ValueError as exc:
        raise ValueError("LIVE_MCP_PROVENANCE_INVALID: invalid OS creation time") from exc
    return value


def _command_line_argv(command_line: str) -> list[str]:
    """Use the operating system's Windows quoting rules, not substring matching."""

    from ctypes import POINTER, WinDLL, byref, c_int, get_last_error
    from ctypes.wintypes import HLOCAL, LPCWSTR, LPWSTR

    parse = WinDLL("shell32", use_last_error=True).CommandLineToArgvW
    parse.argtypes = (LPCWSTR, POINTER(c_int))
    parse.restype = POINTER(LPWSTR)
    release = WinDLL("kernel32", use_last_error=True).LocalFree
    release.argtypes = (HLOCAL,)
    release.restype = HLOCAL
    count = c_int()
    result = parse(command_line, byref(count))
    if not result:
        raise ValueError(f"LIVE_MCP_PROVENANCE_INVALID: cannot parse argv ({get_last_error()})")
    try:
        return [result[index] for index in range(count.value)]
    finally:
        release(result)


def _is_reviewed_mcp_command(command_line: str, directory: Path) -> bool:
    """Match the actual module and the one absolute case argument in the launch contract."""

    if not command_line or "\0" in command_line:
        return False
    argv = _command_line_argv(command_line)
    if len(argv) != 4 or argv[1:3] != ["-m", _MCP_MODULE] or not ntpath.isabs(argv[3]):
        return False
    return ntpath.normcase(ntpath.normpath(argv[3])) == ntpath.normcase(
        ntpath.normpath(str(directory.resolve()))
    )


def resolve_managed_mcp_identity(
    launcher_pid: int, claimed_server_pid: int, directory: Path
) -> ManagedMcpOsIdentity:
    """从 OS 证实 MCP 为本次启动器本体或直接子解释器；绝不信任自报 PID。"""

    if type(launcher_pid) is not int or type(claimed_server_pid) is not int:
        raise ValueError("LIVE_MCP_PROVENANCE_INVALID: non-integer process identity")
    launcher = _checked_record(_windows_process_info(launcher_pid), launcher_pid)
    server = _checked_record(_windows_process_info(claimed_server_pid), claimed_server_pid)
    launcher_time = datetime.fromisoformat(launcher["created_at"])
    server_time = datetime.fromisoformat(server["created_at"])
    if (
        server["name"].casefold() != "python.exe"
        or not _is_reviewed_mcp_command(server["command_line"], directory)
        or (
            claimed_server_pid != launcher_pid
            and (
                server["parent_pid"] != launcher_pid or server_time < launcher_time
            )
        )
    ):
        raise ValueError("LIVE_MCP_PROVENANCE_INVALID: server is not reviewed launch")
    return ManagedMcpOsIdentity(
        launcher_pid=launcher_pid,
        launcher_created_at=launcher["created_at"],
        server_pid=claimed_server_pid,
        server_created_at=server["created_at"],
        server_parent_pid=server["parent_pid"],
        server_command_line=server["command_line"],
    )


def assert_managed_mcp_alive(identity: ManagedMcpOsIdentity, directory: Path) -> None:
    """对每次存活检查重新查询 OS，拒绝 PID 复用、进程退出与身份漂移。"""

    current = resolve_managed_mcp_identity(
        identity.launcher_pid, identity.server_pid, directory
    )
    if current != identity:
        raise ValueError("LIVE_MCP_PROVENANCE_INVALID: managed process identity drifted")
