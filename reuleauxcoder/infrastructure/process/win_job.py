"""Shared Windows Job Object wrapper for process-tree ownership and teardown."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import subprocess
import threading
import time
from typing import Any


class WindowsJobObject:
    """Own one Windows process tree with KILL_ON_JOB_CLOSE semantics."""

    _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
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

        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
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

        self._ctypes = ctypes
        self._kernel32 = kernel32
        self._BasicAccountingInformation = _BasicAccountingInformation
        self._ThreadEntry32 = _ThreadEntry32
        self._lock = threading.Lock()
        self._handle: int | None = None

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise self._error("CreateJobObjectW")
        self._handle = int(job)
        try:
            limits = _ExtendedLimitInformation()
            limits.BasicLimitInformation.LimitFlags = (
                self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            if not kernel32.SetInformationJobObject(
                self._handle,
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

    @classmethod
    def attach_pid(cls, pid: int) -> WindowsJobObject:
        """Create a job and assign an already-running process by PID."""
        job = cls()
        process_handle = None
        try:
            process_handle = job._kernel32.OpenProcess(
                cls._PROCESS_TERMINATE | cls._PROCESS_SET_QUOTA,
                False,
                pid,
            )
            if not process_handle:
                raise job._error("OpenProcess")
            if not job._kernel32.AssignProcessToJobObject(job._handle, process_handle):
                raise job._error("AssignProcessToJobObject")
        except BaseException:
            job.close()
            raise
        finally:
            if process_handle:
                job._kernel32.CloseHandle(process_handle)
        return job

    def launch_suspended(
        self,
        argv: list[str],
        *,
        cwd: Path,
        output: Any,
        env: Mapping[str, str] | None,
    ) -> subprocess.Popen[bytes]:
        """Launch a process suspended, bind it to the job, and resume it."""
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
            if not self._kernel32.AssignProcessToJobObject(self._handle, handle):
                raise self._error("AssignProcessToJobObject")
            self._resume_process_threads(process.pid)
        except BaseException:
            try:
                if self._handle is not None:
                    self._kernel32.TerminateJobObject(self._handle, 1)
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

    def terminate(self) -> None:
        with self._lock:
            handle = self._handle
            if handle is None:
                return
            if not self._kernel32.TerminateJobObject(handle, 1):
                raise self._error("TerminateJobObject")

    def terminate_and_verify(self, process: subprocess.Popen) -> None:
        """Terminate the job, wait for exit, confirm zero active processes, and close."""
        try:
            self.terminate()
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
                    self._handle,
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
        with self._lock:
            handle = self._handle
            self._handle = None
        if handle is not None:
            self._kernel32.CloseHandle(handle)
