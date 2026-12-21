"""Cross-process writer gate for one EvalAgent runtime directory.

The formal server holds this gate for every durable mutation (including the
real executor write, its SQLite receipt and an automatic retest).  The release
backup controller holds the same gate while it copies one recovery point.
Thus a backup is either wholly before or wholly after a mutation; it never
captures a target write without the matching operation receipt.

On Windows the gate is a kernel mutex, so a forcibly terminated process
automatically abandons it.  No stale lock file has to be removed by hand.
"""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Iterator
import os


class RuntimeGateTimeout(TimeoutError):
    """Another writer kept the runtime gate for longer than the wait budget."""


def _gate_name(runtime: Path) -> str:
    canonical = os.path.normcase(os.path.realpath(str(Path(runtime).resolve())))
    return "Local\\EvalAgentRuntimeMutation-" + sha256(canonical.encode("utf-8")).hexdigest()[:40]


@contextmanager
def mutation_gate(runtime: str | Path, *, timeout: float | None = None) -> Iterator[None]:
    """Acquire exclusive runtime mutation ownership.

    ``timeout=None`` waits indefinitely.  A finite timeout raises
    :class:`RuntimeGateTimeout` without changing runtime state.
    """
    path = Path(runtime).resolve()
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateMutexW(None, False, _gate_name(path))
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        milliseconds = 0xFFFFFFFF if timeout is None else max(0, int(timeout * 1000))
        result = kernel32.WaitForSingleObject(handle, milliseconds)
        if result not in (0x00000000, 0x00000080):  # owned or abandoned by a dead owner
            kernel32.CloseHandle(handle)
            if result == 0x00000102:
                raise RuntimeGateTimeout(f"runtime mutation gate busy for {timeout}s")
            raise OSError(f"WaitForSingleObject failed: {result}")
        try:
            yield
        finally:
            kernel32.ReleaseMutex(handle)
            kernel32.CloseHandle(handle)
        return

    # POSIX fallback for development hosts.  ``flock`` is per open file
    # description, so each acquisition opens its own descriptor.
    import fcntl

    path.mkdir(parents=True, exist_ok=True)
    lock_path = path / ".mutation.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = None if timeout is None else __import__("time").monotonic() + timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if timeout is None else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                if deadline is None or __import__("time").monotonic() >= deadline:
                    raise RuntimeGateTimeout(f"runtime mutation gate busy for {timeout}s") from None
                __import__("time").sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


__all__ = ["RuntimeGateTimeout", "mutation_gate"]
