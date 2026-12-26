"""Cooperate across the paired Windows clients, including different terminal processes."""

from __future__ import annotations

import ctypes as ct
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager

# A Win32 mutex is reentrant on a thread. Distinguish separate asyncio tasks too.
_writer = threading.Lock()
HEADERS = {"X-Ling-Input": "desktop.v1"}


@contextmanager
def input_slot() -> Iterator[bool]:
    if not _writer.acquire(blocking=False):
        yield False
        return
    try:
        if sys.platform != "win32":
            yield True
            return
        from ctypes import wintypes as wt

        kernel = ct.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateMutexW
        create.argtypes = (wt.LPVOID, wt.BOOL, wt.LPCWSTR)
        create.restype = wt.HANDLE
        handle = create(None, False, r"Local\LingDesktopInput.v1")
        if not handle:
            yield False
            return
        raw = wt.HANDLE(handle)
        try:
            # WAIT_OBJECT_0 or WAIT_ABANDONED. No wait behind a stalled UI thread.
            if kernel.WaitForSingleObject(raw, 0) not in (0, 0x80):
                yield False
                return
            try:
                yield True
            finally:
                kernel.ReleaseMutex(raw)
        finally:
            kernel.CloseHandle(raw)
    finally:
        _writer.release()


def idle() -> bool:
    with input_slot() as free:
        return free
