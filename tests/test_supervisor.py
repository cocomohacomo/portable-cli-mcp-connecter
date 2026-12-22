import asyncio
import json
import sys
import os
import signal
import tempfile
import unittest

from portable_cli_mcp.supervisor import ChildSpec, Supervisor
from portable_cli_mcp.guardian import (
    _create_windows_kill_job, _close_windows_job, _resume_windows_primary_thread,
)


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_starts_and_stops_child_without_shell(self):
        supervisor = Supervisor([
            ChildSpec(name="test-child", argv=(sys.executable, "-c", "import time; time.sleep(30)"))
        ], shutdown_grace_seconds=1)
        await supervisor.start()
        self.assertEqual(supervisor.statuses[0].state, "running")
        self.assertIsNotNone(supervisor.statuses[0].pid)
        await supervisor.stop()
        self.assertEqual(supervisor.statuses[0].state, "stopped")

    async def test_guardian_reaps_child_when_supervisor_pipe_closes(self):
        guardian = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "portable_cli_mcp.guardian",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert guardian.stdin is not None and guardian.stdout is not None
        guardian.stdin.write((json.dumps({
            "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
            "shutdown_grace_seconds": 1,
        }) + "\n").encode())
        await guardian.stdin.drain()
        ready = json.loads(await asyncio.wait_for(guardian.stdout.readline(), timeout=5))
        self.assertTrue(ready["ready"])
        guardian.stdin.close()
        await asyncio.wait_for(guardian.wait(), timeout=5)
        self.assertEqual(guardian.returncode, 0)


    async def test_guardian_worker_startup_payload_and_readiness_are_pipe_delivered(self):
        code = (
            "import json,sys; cfg=json.loads(sys.stdin.readline()); "
            "print(json.dumps({'ready': True, 'port': 43210, "
            "'identity': {'provider_id': cfg['provider_id'], 'pid': 1, "
            "'generation': 'test-generation', 'protocol_version': 1}}), flush=True); "
            "sys.stdin.read()"
        )
        supervisor = Supervisor([
            ChildSpec(
                name="worker-test", argv=(sys.executable, "-c", code),
                startup_payload={"provider_id": "fake", "ipc_secret": "x" * 48},
                startup_timeout_seconds=5, max_restarts=0,
            )
        ], shutdown_grace_seconds=1)
        await supervisor.start()
        status = supervisor.statuses[0]
        self.assertEqual(status.state, "running")
        self.assertEqual(status.worker["port"], 43210)
        self.assertEqual(status.worker["identity"]["provider_id"], "fake")
        await supervisor.stop()
        self.assertEqual(supervisor.statuses[0].state, "stopped")

    async def test_guardian_drains_worker_stdout_after_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = directory + "/stdin-closed"
            code = (
                "import json,sys,pathlib; cfg=json.loads(sys.stdin.readline()); "
                "print(json.dumps({'ready': True, 'port': 43210, "
                "'identity': {'provider_id': cfg['provider_id'], 'pid': 1, "
                "'generation': 'test-generation', 'protocol_version': 1}}), flush=True); "
                "sys.stdout.write('x' * 2000000); sys.stdout.flush(); "
                "sys.stdin.read(); pathlib.Path(" + repr(marker) + ").write_text('closed')"
            )
            guardian = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "portable_cli_mcp.guardian",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert guardian.stdin is not None and guardian.stdout is not None
            guardian.stdin.write((json.dumps({
                "argv": [sys.executable, "-c", code],
                "startup_payload": {"provider_id": "fake", "ipc_secret": "x" * 48},
                "startup_timeout": 5,
                "shutdown_grace_seconds": 2,
            }) + "\n").encode())
            await guardian.stdin.drain()
            ready = json.loads(await asyncio.wait_for(guardian.stdout.readline(), timeout=5))
            self.assertTrue(ready["ready"])
            guardian.stdin.write(b"STOP\n")
            await guardian.stdin.drain()
            await asyncio.wait_for(guardian.wait(), timeout=5)
            self.assertEqual(guardian.returncode, 0)
            with open(marker, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "closed")

    async def test_worker_crash_restarts_with_a_new_generation_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = os.path.join(directory, "generation-count")
            code = (
                "import json,os,pathlib,sys; cfg=json.loads(sys.stdin.readline()); "
                "path=pathlib.Path(cfg['marker']); "
                "count=int(path.read_text())+1 if path.exists() else 1; "
                "path.write_text(str(count)); "
                "print(json.dumps({'ready': True, 'port': 43210, "
                "'identity': {'provider_id': cfg['provider_id'], 'pid': os.getpid(), "
                "'generation': str(count), 'protocol_version': 1}}), flush=True); "
                "sys.stdin.read()"
            )
            supervisor = Supervisor([
                ChildSpec(
                    name="crash-restart-worker",
                    argv=(sys.executable, "-c", code),
                    startup_payload={"provider_id": "fake", "marker": marker},
                    startup_timeout_seconds=5,
                    max_restarts=1,
                    backoff_base_seconds=0.01,
                    backoff_max_seconds=0.01,
                )
            ], shutdown_grace_seconds=1)
            await supervisor.start()
            try:
                first = supervisor.statuses[0]
                self.assertEqual(first.state, "running")
                first_generation = first.worker["identity"]["generation"]
                first_pid = first.pid
                self.assertEqual(first_generation, "1")
                os.kill(first_pid, signal.SIGTERM)

                replacement = None
                for _ in range(300):
                    status = supervisor.statuses[0]
                    if (
                        status.state == "running"
                        and status.worker is not None
                        and status.worker["identity"]["generation"] != first_generation
                    ):
                        replacement = status
                        break
                    await asyncio.sleep(0.02)
                self.assertIsNotNone(replacement, "worker was not restarted with a new generation")
                self.assertEqual(replacement.worker["identity"]["generation"], "2")
                self.assertEqual(replacement.restart_count, 1)
                self.assertNotEqual(replacement.pid, first_pid)
            finally:
                await supervisor.stop()

    async def test_restart_budget_is_bounded(self):
        supervisor = Supervisor([
            ChildSpec(name="short-lived", argv=(sys.executable, "-c", "raise SystemExit(7)"),
                      max_restarts=1, backoff_base_seconds=0.01, backoff_max_seconds=0.01)
        ])
        await supervisor.start()
        for _ in range(100):
            if supervisor.statuses[0].state == "unavailable":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(supervisor.statuses[0].state, "unavailable")
        self.assertEqual(supervisor.statuses[0].restart_count, 1)
        await supervisor.stop()



    @unittest.skipUnless(os.name == "nt", "Windows Job Objects are Windows-only")
    async def test_windows_job_close_terminates_assigned_worker(self):
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        job = None
        try:
            job = _create_windows_kill_job(child.pid)
            self.assertIsNotNone(job)
            _close_windows_job(job)
            job = None
            await asyncio.wait_for(asyncio.to_thread(child.wait), timeout=5)
            self.assertIsNotNone(child.returncode)
        finally:
            if job is not None:
                _close_windows_job(job)
            if child.poll() is None:
                child.kill()
                child.wait()


    @unittest.skipUnless(os.name == "nt", "Windows Job Objects are Windows-only")
    async def test_windows_job_close_terminates_descendant_tree(self):
        import ctypes
        import pathlib
        import subprocess

        with tempfile.TemporaryDirectory() as directory:
            pid_file = pathlib.Path(directory) / "grandchild.pid"
            child_code = (
                "import pathlib,subprocess,sys,time; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
                "pathlib.Path(" + repr(str(pid_file)) + ").write_text(str(p.pid)); "
                "time.sleep(30)"
            )
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", child_code,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000004,
            )
            job = None
            grandchild_handle = None
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.WaitForSingleObject.restype = ctypes.c_uint32
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            try:
                job = _create_windows_kill_job(child.pid)
                self.assertIsNotNone(job)
                _resume_windows_primary_thread(child.pid)
                for _ in range(250):
                    if pid_file.exists():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(pid_file.exists(), "descendant did not start")
                grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
                grandchild_handle = kernel32.OpenProcess(0x00100000, False, grandchild_pid)
                self.assertTrue(grandchild_handle, "could not open descendant process handle")
                _close_windows_job(job)
                job = None
                await asyncio.wait_for(child.wait(), timeout=5)
                wait_result = await asyncio.to_thread(
                    kernel32.WaitForSingleObject, grandchild_handle, 5000
                )
                self.assertEqual(wait_result, 0, "Job close did not terminate descendant")
            finally:
                if job is not None:
                    _close_windows_job(job)
                if grandchild_handle:
                    kernel32.CloseHandle(grandchild_handle)
                if child.returncode is None:
                    child.kill()
                    await child.wait()


    @unittest.skipUnless(os.name == "nt", "Windows Guardian Job Object behavior is Windows-only")
    async def test_killing_guardian_terminates_child_and_descendant_tree(self):
        import ctypes
        import pathlib

        with tempfile.TemporaryDirectory() as directory:
            started_file = pathlib.Path(directory) / "child-started"
            grandchild_file = pathlib.Path(directory) / "grandchild.pid"
            child_code = (
                "import pathlib,subprocess,sys,time; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                "pathlib.Path(" + repr(str(grandchild_file)) + ").write_text(str(p.pid)); "
                "pathlib.Path(" + repr(str(started_file)) + ").write_text('started'); "
                "time.sleep(60)"
            )
            guardian = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "portable_cli_mcp.guardian",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            child_handle = None
            grandchild_handle = None
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.WaitForSingleObject.restype = ctypes.c_uint32
            kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.TerminateProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            try:
                assert guardian.stdin is not None and guardian.stdout is not None
                spec = {
                    "argv": [sys.executable, "-c", child_code],
                    "cwd": os.getcwd(),
                    "shutdown_grace_seconds": 0.1,
                }
                guardian.stdin.write((json.dumps(spec) + "\n").encode())
                await guardian.stdin.drain()
                ready_line = await asyncio.wait_for(guardian.stdout.readline(), timeout=10)
                ready = json.loads(ready_line.decode("utf-8"))
                self.assertIs(ready.get("ready"), True)
                child_pid = int(ready["pid"])
                for _ in range(250):
                    if started_file.exists() and grandchild_file.exists():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(started_file.exists(), "Guardian child did not start")
                self.assertTrue(grandchild_file.exists(), "Guardian descendant did not start")
                grandchild_pid = int(grandchild_file.read_text(encoding="utf-8"))
                access = 0x00100000 | 0x0001
                child_handle = kernel32.OpenProcess(access, False, child_pid)
                grandchild_handle = kernel32.OpenProcess(access, False, grandchild_pid)
                self.assertTrue(child_handle, "could not open Guardian child process")
                self.assertTrue(grandchild_handle, "could not open Guardian descendant process")

                # Abrupt termination bypasses Guardian's graceful STOP path.
                guardian.kill()
                await asyncio.wait_for(guardian.wait(), timeout=5)
                child_wait = await asyncio.to_thread(
                    kernel32.WaitForSingleObject, child_handle, 5000
                )
                grandchild_wait = await asyncio.to_thread(
                    kernel32.WaitForSingleObject, grandchild_handle, 5000
                )
                self.assertEqual(child_wait, 0, "Guardian death did not terminate its child")
                self.assertEqual(grandchild_wait, 0, "Guardian death did not terminate descendants")
            finally:
                if guardian.returncode is None:
                    guardian.kill()
                    await guardian.wait()
                for handle in (child_handle, grandchild_handle):
                    if handle:
                        if kernel32.WaitForSingleObject(handle, 0) != 0:
                            kernel32.TerminateProcess(handle, 1)
                        kernel32.CloseHandle(handle)
                if guardian.stdin is not None:
                    guardian.stdin.close()
                    try:
                        await guardian.stdin.wait_closed()
                    except (ConnectionError, OSError):
                        pass

    @unittest.skipUnless(os.name == "nt", "Windows suspended process creation is Windows-only")
    async def test_windows_worker_is_suspended_until_job_assignment(self):
        import pathlib
        import subprocess

        with tempfile.TemporaryDirectory() as directory:
            marker = pathlib.Path(directory) / "started"
            code = (
                "import pathlib,time; pathlib.Path(" + repr(str(marker)) +
                ").write_text('started'); time.sleep(30)"
            )
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", code,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000004
                ),
            )
            job = None
            try:
                await asyncio.sleep(0.2)
                self.assertFalse(marker.exists(), "suspended process executed before Job assignment")
                job = _create_windows_kill_job(child.pid)
                _resume_windows_primary_thread(child.pid)
                for _ in range(50):
                    if marker.exists():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(marker.exists(), "primary thread did not resume after Job assignment")
                _close_windows_job(job)
                job = None
                await asyncio.wait_for(child.wait(), timeout=5)
                self.assertIsNotNone(child.returncode)
            finally:
                if job is not None:
                    _close_windows_job(job)
                if child.returncode is None:
                    child.kill()
                    await child.wait()

if __name__ == "__main__":
    unittest.main()
