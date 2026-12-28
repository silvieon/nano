"""Windows confinement: low-integrity processes, no elevation needed.

Mandatory integrity control is checked before file permissions. Everything a
user owns is *medium* integrity by default and refuses writes from *low*
processes, so a command started with a low-integrity token can write only to
directories labelled low (the space and the workspace), and cannot touch the
registry, other processes, or anything else of the user's. Paths labelled
"no read up" (:data:`PRIVATE`) are unreadable to it as well. Children inherit
the token, so this holds for the whole process tree.
"""

from __future__ import annotations

import ctypes
import functools
import msvcrt
import os
import threading
from ctypes import wintypes as w

WRITABLE = "S:(ML;OICI;NW;;;LW)"           # low: confined commands own it
PRIVATE = "S:(ML;OICI;NRNWNX;;;ME)"        # medium, and unreadable from below

_adv = ctypes.WinDLL("advapi32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_P = ctypes.c_void_p


def _proto(fn, restype, *argtypes):
    fn.restype, fn.argtypes = restype, argtypes
    return fn


_CurrentProcess = _proto(_k32.GetCurrentProcess, w.HANDLE)
_CloseHandle = _proto(_k32.CloseHandle, w.BOOL, w.HANDLE)
_LocalFree = _proto(_k32.LocalFree, _P, _P)
_OpenProcessToken = _proto(_adv.OpenProcessToken, w.BOOL, w.HANDLE, w.DWORD, _P)
_CreateRestrictedToken = _proto(_adv.CreateRestrictedToken, w.BOOL, w.HANDLE, w.DWORD, w.DWORD, _P,
                                w.DWORD, _P, w.DWORD, _P, _P)
_StringToSid = _proto(_adv.ConvertStringSidToSidW, w.BOOL, w.LPCWSTR, _P)
_GetLengthSid = _proto(_adv.GetLengthSid, w.DWORD, _P)
_SetTokenInformation = _proto(_adv.SetTokenInformation, w.BOOL, w.HANDLE, ctypes.c_int, _P, w.DWORD)
_StringToSd = _proto(_adv.ConvertStringSecurityDescriptorToSecurityDescriptorW, w.BOOL, w.LPCWSTR, w.DWORD, _P, _P)
_GetSacl = _proto(_adv.GetSecurityDescriptorSacl, w.BOOL, _P, _P, _P, _P)
_SetNamedSecurityInfo = _proto(_adv.SetNamedSecurityInfoW, w.DWORD, w.LPWSTR, ctypes.c_int, w.DWORD, _P, _P, _P, _P)
_CreateProcessAsUser = _proto(_adv.CreateProcessAsUserW, w.BOOL, w.HANDLE, w.LPCWSTR, w.LPWSTR, _P, _P, w.BOOL,
                              w.DWORD, _P, w.LPCWSTR, _P, _P)
_CreateJobObject = _proto(_k32.CreateJobObjectW, w.HANDLE, _P, w.LPCWSTR)
_SetJobInfo = _proto(_k32.SetInformationJobObject, w.BOOL, w.HANDLE, ctypes.c_int, _P, w.DWORD)
_AssignJob = _proto(_k32.AssignProcessToJobObject, w.BOOL, w.HANDLE, w.HANDLE)
_TerminateJob = _proto(_k32.TerminateJobObject, w.BOOL, w.HANDLE, w.UINT)
_TerminateProcess = _proto(_k32.TerminateProcess, w.BOOL, w.HANDLE, w.UINT)
_ResumeThread = _proto(_k32.ResumeThread, w.DWORD, w.HANDLE)
_Wait = _proto(_k32.WaitForSingleObject, w.DWORD, w.HANDLE, w.DWORD)
_GetExitCode = _proto(_k32.GetExitCodeProcess, w.BOOL, w.HANDLE, _P)
_GetWindowStation = _proto(_u32.GetProcessWindowStation, w.HANDLE)
_GetUserObjectInformation = _proto(_u32.GetUserObjectInformationW, w.BOOL, w.HANDLE, ctypes.c_int, _P, w.DWORD, _P)
_SetUserObjectSecurity = _proto(_u32.SetUserObjectSecurity, w.BOOL, w.HANDLE, _P, _P)
_CreateDesktop = _proto(_u32.CreateDesktopW, w.HANDLE, w.LPCWSTR, _P, _P, w.DWORD, w.DWORD, _P)


def _check(ok) -> None:
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


def is_elevated() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def set_label(path: str, sddl: str) -> None:
    """Set a path's integrity label; it propagates to existing and new children."""
    sd = _P()
    _check(_StringToSd(sddl, 1, ctypes.byref(sd), None))
    try:
        sacl, present, defaulted = _P(), w.BOOL(), w.BOOL()
        _check(_GetSacl(sd, ctypes.byref(present), ctypes.byref(sacl), ctypes.byref(defaulted)))
        err = _SetNamedSecurityInfo(path, 1, 0x10, None, None, None, sacl)  # FILE_OBJECT, LABEL
        if err:
            raise ctypes.WinError(err)
    finally:
        _LocalFree(sd)


@functools.cache
def service_desktop() -> str | None:
    """The desktop for confined commands when Nano runs as a service; None where a user is logged in.

    A program that uses user32, as PowerShell does, attaches to a desktop when it starts. Windows
    labels the desktop a user sees low; the invisible one of a service it does not, and there such
    programs die with 0xC0000142. So commands get a desktop of their own, labelled low.
    """
    station, needed = ctypes.create_unicode_buffer(256), w.DWORD()
    _check(_GetUserObjectInformation(_GetWindowStation(), 2, station, ctypes.sizeof(station), ctypes.byref(needed)))
    if station.value.lower() == "winsta0":
        return None
    desktop = _CreateDesktop("nano", None, None, 0, 0x000F01FF, None)  # kept open: it lives as long as a handle
    _check(desktop)
    sd, what = _P(), w.DWORD(0x10)  # LABEL_SECURITY_INFORMATION
    _check(_StringToSd("S:(ML;;NW;;;LW)", 1, ctypes.byref(sd), None))
    try:
        _check(_SetUserObjectSecurity(desktop, ctypes.byref(what), sd))
    finally:
        _LocalFree(sd)
    return f"{station.value}\\nano"


class _SidAttr(ctypes.Structure):
    _fields_ = [("sid", _P), ("attributes", w.DWORD)]


def _low_token() -> w.HANDLE:
    """This process's token, with every privilege removed and integrity lowered."""
    own, low, sid = w.HANDLE(), w.HANDLE(), _P()
    # ASSIGN_PRIMARY | DUPLICATE | QUERY | ADJUST_DEFAULT
    _check(_OpenProcessToken(_CurrentProcess(), 0x0001 | 0x0002 | 0x0008 | 0x0080, ctypes.byref(own)))
    try:
        _check(_CreateRestrictedToken(own, 0x1, 0, None, 0, None, 0, None, ctypes.byref(low)))  # DISABLE_MAX_PRIVILEGE
        _check(_StringToSid("S-1-16-4096", ctypes.byref(sid)))  # low mandatory level
        try:
            label = _SidAttr(sid, 0x20)  # SE_GROUP_INTEGRITY
            _check(_SetTokenInformation(low, 25, ctypes.byref(label),
                                        ctypes.sizeof(label) + _GetLengthSid(sid)))  # TokenIntegrityLevel
        except OSError:
            _CloseHandle(low)
            raise
        finally:
            _LocalFree(sid)
    finally:
        _CloseHandle(own)
    return low


class _Startup(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                ("x", w.DWORD), ("y", w.DWORD), ("xs", w.DWORD), ("ys", w.DWORD), ("xc", w.DWORD), ("yc", w.DWORD),
                ("fill", w.DWORD), ("flags", w.DWORD), ("show", w.WORD), ("cb2", w.WORD), ("reserved2", _P),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE)]


class _ProcInfo(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class _BasicLimits(ctypes.Structure):
    _fields_ = [("t1", ctypes.c_int64), ("t2", ctypes.c_int64), ("flags", w.DWORD), ("ws1", ctypes.c_size_t),
                ("ws2", ctypes.c_size_t), ("procs", w.DWORD), ("affinity", ctypes.c_size_t),
                ("priority", w.DWORD), ("scheduling", w.DWORD)]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", _BasicLimits), ("io", ctypes.c_ulonglong * 6), ("m1", ctypes.c_size_t),
                ("m2", ctypes.c_size_t), ("m3", ctypes.c_size_t), ("m4", ctypes.c_size_t)]


def _job() -> w.HANDLE:
    job = _CreateJobObject(None, None)
    _check(job)
    limits = _ExtendedLimits()
    limits.basic.flags = 0x2000  # KILL_ON_JOB_CLOSE; no breakaway, so the whole tree stays in the job
    ui = w.DWORD(0xFF)  # no clipboard, foreign windows, display settings, logoff/shutdown, ...
    try:
        _check(_SetJobInfo(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        _check(_SetJobInfo(job, 4, ctypes.byref(ui), ctypes.sizeof(ui)))
    except OSError:
        _CloseHandle(job)
        raise
    return job


# Pipe handles are inheritable only while a process is being created. The lock
# keeps concurrent commands from inheriting each other's pipes.
_spawn_lock = threading.Lock()


class LowProcess:
    """A ``subprocess.Popen``-like handle on a confined process tree."""

    def __init__(self, cmdline: str, cwd: str, env: dict[str, str]) -> None:
        block = ctypes.create_unicode_buffer(
            "\0".join(f"{k}={v}" for k, v in sorted(env.items(), key=lambda i: i[0].upper())) + "\0")
        self.job = _job()
        fds: list[int] = []
        try:
            token = _low_token()
            try:
                with _spawn_lock:
                    pipes = [os.pipe() for _ in range(3)]
                    fds = [fd for p in pipes for fd in p]
                    (in_r, in_w), (out_r, out_w), (err_r, err_w) = pipes
                    child = (in_r, out_w, err_w)
                    si = _Startup(cb=ctypes.sizeof(_Startup), desktop=service_desktop(),
                                  flags=0x100)  # USESTDHANDLES
                    si.stdin, si.stdout, si.stderr = (msvcrt.get_osfhandle(fd) for fd in child)
                    for fd in child:
                        os.set_inheritable(fd, True)
                    pi = _ProcInfo()
                    # SUSPENDED | UNICODE_ENVIRONMENT | NO_WINDOW: in the job before its first instruction.
                    _check(_CreateProcessAsUser(token, None, ctypes.create_unicode_buffer(cmdline), None, None, True,
                                                0x4 | 0x400 | 0x08000000, block, cwd,
                                                ctypes.byref(si), ctypes.byref(pi)))
                    for fd in child:
                        os.close(fd)
                        fds.remove(fd)
            finally:
                _CloseHandle(token)
            self.handle, self.pid = pi.process, pi.pid
            try:
                _check(_AssignJob(self.job, pi.process))
            except OSError:
                _TerminateProcess(pi.process, 1)
                _CloseHandle(pi.process)
                raise
            else:
                _ResumeThread(pi.thread)
            finally:
                _CloseHandle(pi.thread)
        except BaseException:
            for fd in fds:
                os.close(fd)
            _CloseHandle(self.job)
            raise
        self.stdin = os.fdopen(in_w, "wb")
        self.stdout = os.fdopen(out_r, "rb", 0)
        self.stderr = os.fdopen(err_r, "rb", 0)

    def poll(self) -> int | None:
        if _Wait(self.handle, 0) != 0:
            return None
        code = w.DWORD()
        _check(_GetExitCode(self.handle, ctypes.byref(code)))
        return code.value

    def kill_tree(self) -> None:
        _TerminateJob(self.job, 1)

    def close(self) -> None:
        _CloseHandle(self.handle)
        _CloseHandle(self.job)
