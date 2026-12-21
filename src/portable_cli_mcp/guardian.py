"""Guardian process: reap a worker and its provider process tree on parent loss."""
from __future__ import annotations

import asyncio
import json
import os
import queue
import signal
import sys
import threading
import ctypes
from ctypes import wintypes
from typing import Any


def _read_commands(events: queue.Queue[str | None]) -> None:
    try:
        for line in sys.stdin:
            events.put(line)
    finally:
        events.put(None)


def _create_windows_kill_job(pid: int):
    """Return a kill-on-close Job Object owning pid and its descendants."""
    if os.name != "nt":
        return None

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    process_handle = None
    try:
        limits = EXTENDED_LIMIT()
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        process_handle = kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel32.AssignProcessToJobObject(job, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())
        return job
    except BaseException:
        kernel32.CloseHandle(job)
        raise
    finally:
        if process_handle:
            kernel32.CloseHandle(process_handle)


def _resume_windows_primary_thread(pid: int) -> None:
    """Resume the initial thread only after the process joins its Job Object."""
    if os.name != "nt":
        return

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
    kernel32.Thread32First.restype = wintypes.BOOL
    kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
    kernel32.Thread32Next.restype = wintypes.BOOL
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if not snapshot or snapshot == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        thread_ids: list[int] = []
        ctypes.set_last_error(0)
        ok = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        if not ok:
            error = ctypes.get_last_error()
            if error != 18:  # ERROR_NO_MORE_FILES
                raise ctypes.WinError(error)
        while ok:
            if entry.th32OwnerProcessID == pid:
                thread_ids.append(int(entry.th32ThreadID))
            ctypes.set_last_error(0)
            ok = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
            if not ok:
                error = ctypes.get_last_error()
                if error != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(error)
        if len(thread_ids) != 1:
            raise RuntimeError(
                f"expected one suspended primary thread for pid {pid}, found {len(thread_ids)}"
            )
        thread = kernel32.OpenThread(0x0002, False, thread_ids[0])
        if not thread:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            previous_suspend_count = kernel32.ResumeThread(thread)
            if previous_suspend_count == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            if previous_suspend_count != 1:
                raise RuntimeError(
                    "unexpected primary-thread suspend count; refusing partial resume"
                )
        finally:
            kernel32.CloseHandle(thread)
    finally:
        kernel32.CloseHandle(snapshot)


def _close_windows_job(job_handle) -> None:
    if job_handle and os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle(job_handle)


async def _drain_stdout(reader: asyncio.StreamReader) -> None:
    """Continuously drain worker logs after consuming its readiness frame."""
    while await reader.read(65536):
        pass


async def _stop_child(process: asyncio.subprocess.Process, grace: float) -> None:
    if process.returncode is not None:
        return
    if process.stdin is not None:
        process.stdin.close()
    try:
        await asyncio.wait_for(process.wait(), timeout=grace)
        return
    except TimeoutError:
        pass
    try:
        if os.name == "nt":
            process.terminate()
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=grace)
    except TimeoutError:
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()
        await process.wait()


async def _main() -> int:
    events: queue.Queue[str | None] = queue.Queue()
    threading.Thread(target=_read_commands, args=(events,), daemon=True).start()
    first = None
    received = False
    while not received:
        try:
            first = events.get_nowait()
            received = True
        except queue.Empty:
            await asyncio.sleep(0.02)
    if first is None:
        return 70
    child = None
    stdout_drain: asyncio.Task | None = None
    job_handle = None
    try:
        spec: dict[str, Any] = json.loads(first)
        argv = spec["argv"]
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise ValueError("invalid argv")
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            subprocess = __import__("subprocess")
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_SUSPENDED", 0x00000004)
            )
        else:
            kwargs["start_new_session"] = True
        worker_mode = "startup_payload" in spec
        child = await asyncio.create_subprocess_exec(
            *argv, cwd=spec.get("cwd"), env=os.environ.copy(),
            stdin=asyncio.subprocess.PIPE if worker_mode else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if worker_mode else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, **kwargs,
        )
        if os.name == "nt":
            # The primary thread is still suspended: assign it before provider
            # code can execute or create descendants.
            job_handle = _create_windows_kill_job(child.pid)
            _resume_windows_primary_thread(child.pid)
        worker_ready = None
        if worker_mode:
            assert child.stdin is not None and child.stdout is not None
            child.stdin.write((json.dumps(spec["startup_payload"], separators=(",", ":")) + "\n").encode())
            await child.stdin.drain()
            line = await asyncio.wait_for(child.stdout.readline(), timeout=float(spec.get("startup_timeout", 30)))
            if not line or len(line) > 65536:
                raise RuntimeError("worker readiness frame missing or oversized")
            worker_ready = json.loads(line.decode("utf-8"))
            if not isinstance(worker_ready, dict) or worker_ready.get("ready") is not True:
                raise RuntimeError("worker failed readiness handshake")
            # The first line is the readiness frame. Drain all subsequent stdout
            # so SDK/provider diagnostics cannot fill the pipe and deadlock shutdown.
            stdout_drain = asyncio.create_task(_drain_stdout(child.stdout))
        grace = float(spec.get("shutdown_grace_seconds", 8.0))
        print(json.dumps({"ready": True, "pid": child.pid, "worker": worker_ready},
                         separators=(",", ":")), flush=True)
    except Exception as exc:
        if child is not None:
            await _stop_child(child, 1.0)
        if stdout_drain is not None:
            await asyncio.gather(stdout_drain, return_exceptions=True)
        _close_windows_job(job_handle)
        print(json.dumps({"error": type(exc).__name__}), flush=True)
        return 71

    while child.returncode is None:
        try:
            command = events.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.05)
            continue
        if command is None or command.strip().upper() == "STOP":
            await _stop_child(child, grace)
            if stdout_drain is not None:
                await asyncio.gather(stdout_drain, return_exceptions=True)
            _close_windows_job(job_handle)
            return 0
    if stdout_drain is not None:
        await asyncio.gather(stdout_drain, return_exceptions=True)
    _close_windows_job(job_handle)
    return int(child.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
