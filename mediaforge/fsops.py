"""How many file operations this process really performed.

A disk is charged per operation, not per byte: a sequential read of a whole film
is a handful of requests, while a walk of 17 000 clone entries is tens of
thousands of directory reads and ``QueryInformation`` calls, and on a 5400-rpm
drive it is that rate - not the megabytes - that keeps the heads moving.

So the clone-tree pass reports what it did rather than modelling it: the
process's own I/O counters, read either side of a walk. The count includes every
file operation the process issues (``CreateFile``, ``QueryDirectory``,
``QueryInformation``, read, write), which is exactly the number a background task
has to keep small. Off Windows there is no such counter, and a pass simply says
nothing about operations instead of inventing a figure.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

if sys.platform == "win32":

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessIoCounters.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_IoCounters),
    ]
    _kernel32.GetProcessIoCounters.restype = wintypes.BOOL


def file_operations() -> int | None:
    """Every file operation this process has completed so far.

    ``None`` when the platform cannot answer: a caller compares two readings, so
    a missing counter is reported as "no number", never as zero operations.
    """
    if sys.platform != "win32":
        return None
    counters = _IoCounters()
    if not _kernel32.GetProcessIoCounters(
        _kernel32.GetCurrentProcess(), ctypes.byref(counters)
    ):
        return None
    return int(
        counters.ReadOperationCount
        + counters.WriteOperationCount
        + counters.OtherOperationCount
    )
