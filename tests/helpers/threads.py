"""Counting the process's threads, native ones included, which `threading` does not see."""

import gc
import os
from collections.abc import Callable
from pathlib import Path

import pytest

_TASKS = Path("/proc/self/task")
# Room for a worker thread the process starts for its own reasons; a leak is one pool of threads per file.
THREAD_SLACK = 5


def threads_left_by(work: Callable[[], object]) -> int:
    """How many more threads the process has after `work`, with garbage collection switched off: what only a
    collection would end is counted. Skips the test where the system does not list a process's threads."""
    if not _TASKS.is_dir():
        pytest.skip("no /proc/self/task to count the threads in")
    gc.collect()
    before = len(os.listdir(_TASKS))
    enabled = gc.isenabled()
    gc.disable()
    try:
        work()
        return len(os.listdir(_TASKS)) - before
    finally:
        if enabled:
            gc.enable()
