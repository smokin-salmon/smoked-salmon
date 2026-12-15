"""flush_stdin throws away the keys typed ahead of a question, and nothing salmon wrote to the terminal."""

import os
import select
import sys

import pytest

from salmon.common import flush_stdin

pytestmark = pytest.mark.skipif(os.name != "posix", reason="a pty and termios are POSIX only")


@pytest.fixture
def terminal(monkeypatch):
    """A pty with salmon's stdin on it: yields the terminal's end (master) and salmon's (slave)."""
    import pty

    master, slave = pty.openpty()
    with os.fdopen(slave, "r", closefd=False) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        try:
            yield master, slave
        finally:
            os.close(master)
            os.close(slave)


def _pending(fd: int) -> bytes:
    """What can be read from `fd`: it reads until nothing more arrives for 0.2 seconds, so it waits that long at the
    end, and the whole 0.2 seconds when there is nothing at all."""
    data = b""
    while select.select([fd], [], [], 0.2)[0]:
        chunk = os.read(fd, 1024)
        if not chunk:
            break
        data += chunk
    return data


def _write_without_blocking(fd: int, data: bytes) -> None:
    """Write all of `data` to `fd`, or skip the test where the pty holds less than that unread."""
    os.set_blocking(fd, False)
    try:
        while data:
            data = data[os.write(fd, data) :]
    except BlockingIOError:
        pytest.skip("this pty holds less unread output than the test needs")
    finally:
        os.set_blocking(fd, True)


def test_output_the_terminal_has_not_read_yet_still_reaches_it(terminal) -> None:
    # The terminal spectrals viewer leaves the alternate screen just before the lossy-master question flushes, while
    # the terminal is still busy drawing its images: that output must not be thrown away with the keys.
    master, slave = terminal
    # What the terminal is behind on, as it is with the images. On Linux, this fills what the terminal's side of the
    # pty holds, so the exit sequence stays in the buffer an output flush empties. Without it, the kernel may move the
    # sequence on before the flush, and the test would miss the bug now and then. macOS and the BSDs keep everything
    # the terminal has not read in the queue an output flush empties, and hold too little to take this much, so they
    # need nothing in front of it.
    behind = b"x" * 8192 if sys.platform.startswith("linux") else b""
    _write_without_blocking(slave, behind + b"\x1b[?1049l")

    flush_stdin()

    received = _pending(master)
    assert received == behind + b"\x1b[?1049l"


def test_keys_typed_ahead_are_thrown_away(terminal) -> None:
    master, slave = terminal
    os.write(master, b"y\n")
    assert select.select([slave], [], [], 1)[0]

    flush_stdin()

    assert not select.select([slave], [], [], 0.2)[0]
