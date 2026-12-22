"""Local unattended checks and workspace file evidence."""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Callable

from reuleauxcoder.domain.exec import ExecSpec
from reuleauxcoder.domain.jobs import JobSpec
from reuleauxcoder.domain.workspace import portable_glob_match
from reuleauxcoder.infrastructure.persistence.job_store import JobJournal


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def protected_snapshot(spec: ExecSpec) -> dict[str, str]:
    if not spec.protect:
        return {}
    workspace = Path(spec.workspace)
    snapshot = {}

    def fail(error):
        raise error  # os.walk silently skips unreadable directories by default.

    for directory, dirs, files in os.walk(workspace, onerror=fail):
        if ".git" in dirs:
            dirs.remove(".git")
        for name in files:
            path = Path(directory) / name
            relative = path.relative_to(workspace).as_posix()
            if not any(portable_glob_match(relative, g) for g in spec.protect):
                continue
            if path.is_file() and path.resolve().is_relative_to(workspace):
                snapshot[relative] = _sha256(path)
            elif path.is_symlink():
                # Record the link itself without reading outside the workspace.
                snapshot[relative] = hashlib.sha256(
                    os.fsencode(os.readlink(path))
                ).hexdigest()
    return snapshot


def _stop_check(process: subprocess.Popen) -> None:
    if os.name == "nt":
        killed = subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            check=False,
            timeout=10,
        )
        if killed.returncode != 0 and process.poll() is None:
            raise OSError("Could not stop the verification process tree")
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


class _WindowsCheckJob:
    """Own one Windows verification process tree from launch to teardown."""

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
    _CREATE_SUSPENDED = 0x00000004
    _CREATE_NEW_PROCESS_GROUP = 0x00000200
    _TH32CS_SNAPTHREAD = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _BasicLimitInformation(ctypes.Structure):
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

        class _ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimitInformation),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        class _BasicAccountingInformation(ctypes.Structure):
            _fields_ = [
                ("TotalUserTime", ctypes.c_longlong),
                ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong),
                ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD),
                ("TotalTerminatedProcesses", wintypes.DWORD),
            ]

        class _ThreadEntry32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ThreadID", wintypes.DWORD),
                ("th32OwnerProcessID", wintypes.DWORD),
                ("tpBasePri", wintypes.LONG),
                ("tpDeltaPri", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
            ]

        self._ctypes = ctypes
        self._ExtendedLimitInformation = _ExtendedLimitInformation
        self._BasicAccountingInformation = _BasicAccountingInformation
        self._ThreadEntry32 = _ThreadEntry32
        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
        ]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.Thread32First.restype = wintypes.BOOL
        kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.Thread32Next.restype = wintypes.BOOL
        kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenThread.restype = wintypes.HANDLE
        kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
        kernel32.ResumeThread.restype = wintypes.DWORD
        self._kernel32 = kernel32
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise self._error("CreateJobObjectW")
        self._job = job
        try:
            limits = _ExtendedLimitInformation()
            limits.BasicLimitInformation.LimitFlags = (
                self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            if not kernel32.SetInformationJobObject(
                self._job,
                self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                raise self._error("SetInformationJobObject")
        except BaseException:
            self.close()
            raise

    def _error(self, name: str) -> OSError:
        code = getattr(self._ctypes, "get_last_error")()
        return getattr(self._ctypes, "WinError")(code, f"{name} failed")

    def launch(
        self,
        argv: list[str],
        *,
        cwd: Path,
        output,
        env: Mapping[str, str] | None,
    ) -> subprocess.Popen[bytes]:
        try:
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=(
                    self._CREATE_NEW_PROCESS_GROUP | self._CREATE_SUSPENDED
                ),
            )
        except BaseException:
            self.close()
            raise
        try:
            handle = int(process._handle)  # type: ignore[attr-defined]
            if not self._kernel32.AssignProcessToJobObject(self._job, handle):
                raise self._error("AssignProcessToJobObject")
            self._resume_process_threads(process.pid)
        except BaseException:
            try:
                self._kernel32.TerminateJobObject(self._job, 1)
            finally:
                try:
                    process.kill()
                except OSError:
                    pass
                self.close()
            raise
        return process

    def _resume_process_threads(self, pid: int) -> None:
        kernel32 = self._kernel32
        snapshot = kernel32.CreateToolhelp32Snapshot(self._TH32CS_SNAPTHREAD, 0)
        invalid = self._ctypes.c_void_p(-1).value
        if not snapshot or snapshot == invalid:
            raise self._error("CreateToolhelp32Snapshot")
        resumed = 0
        try:
            entry = self._ThreadEntry32()
            entry.dwSize = self._ctypes.sizeof(self._ThreadEntry32)
            more = kernel32.Thread32First(snapshot, self._ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == pid:
                    thread = kernel32.OpenThread(
                        self._THREAD_SUSPEND_RESUME, False, entry.th32ThreadID
                    )
                    if not thread:
                        raise self._error("OpenThread")
                    try:
                        if kernel32.ResumeThread(thread) == 0xFFFFFFFF:
                            raise self._error("ResumeThread")
                        resumed += 1
                    finally:
                        kernel32.CloseHandle(thread)
                more = kernel32.Thread32Next(snapshot, self._ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot)
        if resumed == 0:
            raise OSError("Could not resume the suspended verification process")

    def terminate_and_verify(self, process: subprocess.Popen) -> None:
        try:
            if not self._kernel32.TerminateJobObject(self._job, 1):
                raise self._error("TerminateJobObject")
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired as error:
                process.kill()
                process.wait(timeout=10)
                raise OSError(
                    "Verification process did not exit after job termination"
                ) from error
            deadline = time.monotonic() + 5.0
            while True:
                info = self._BasicAccountingInformation()
                if not self._kernel32.QueryInformationJobObject(
                    self._job,
                    self._JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                    self._ctypes.byref(info),
                    self._ctypes.sizeof(info),
                    None,
                ):
                    raise self._error("QueryInformationJobObject")
                if info.ActiveProcesses == 0:
                    return
                if time.monotonic() >= deadline:
                    raise OSError(
                        "Verification process tree still has "
                        f"{info.ActiveProcesses} active process(es)"
                    )
                time.sleep(0.05)
        finally:
            self.close()

    def close(self) -> None:
        job = getattr(self, "_job", None)
        if job:
            self._kernel32.CloseHandle(job)
            self._job = None


def verify_outputs(
    spec: JobSpec | ExecSpec,
    journal: JobJournal,
    stopped: Callable[[], bool | str | None],
    *,
    env: Mapping[str, str] | None = None,
) -> dict:
    workspace = Path(spec.workspace)
    exec_run = isinstance(spec, ExecSpec)
    effective_env = dict(env) if env is not None else None
    artifacts, checks = [], []
    for index, check in enumerate(spec.checks):
        argv = list(check.argv)
        if os.name == "nt" and effective_env and effective_env.get("PATH"):
            resolved = shutil.which(argv[0], path=effective_env["PATH"])
            if resolved is not None:
                argv[0] = resolved
        log = (
            journal.path
            / "attempts"
            / f"{journal.state['attempt_id']}-check-{index}.log"
        )
        descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            check_job = None
            try:
                if os.name == "nt":
                    check_job = _WindowsCheckJob()
                    process = check_job.launch(
                        argv,
                        cwd=workspace,
                        output=output,
                        env=effective_env,
                    )
                else:
                    process = subprocess.Popen(
                        argv,
                        cwd=workspace,
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        env=effective_env,
                        start_new_session=True,
                    )
            except (OSError, ValueError) as error:
                if check_job is not None:
                    check_job.close()
                if not exec_run:
                    raise
                output.write(str(error).encode("utf-8"))
                exit_code, timed_out = None, False
            else:
                deadline = time.monotonic() + check.timeout_seconds
                timed_out = False
                try:
                    while process.poll() is None:
                        if stopped() or time.monotonic() >= deadline:
                            timed_out = True
                            break
                        time.sleep(0.1)
                finally:
                    # Exec checks may leave children even after a successful exit.
                    if check_job is not None:
                        check_job.terminate_and_verify(process)
                    elif exec_run or process.poll() is None:
                        _stop_check(process)
                exit_code = process.returncode
            checks.append(
                {
                    "argv": check.argv,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "log": str(log),
                }
            )
        if stopped():
            break
    for name in spec.artifacts:
        try:
            path = (workspace / name).resolve()
            if not path.is_relative_to(workspace) or not path.is_file():
                artifacts.append(
                    {"path": name, "error": "Required workspace file is missing"}
                )
                continue
            artifacts.append(
                {"path": name, "size": path.stat().st_size, "sha256": _sha256(path)}
            )
        except (OSError, RuntimeError, ValueError) as error:
            if not exec_run:
                raise
            artifacts.append({"path": name, "error": str(error)})
    passed = all("error" not in item for item in artifacts) and all(
        item["exit_code"] == 0 and not item["timed_out"] for item in checks
    )
    return {
        "passed": passed,
        "artifacts": artifacts,
        "checks": checks,
        "basis": "declared_checks"
        if spec.checks or spec.artifacts
        else "agent_reported",
    }
