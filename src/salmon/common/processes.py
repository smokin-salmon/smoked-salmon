"""Reading what a program salmon runs prints, as it prints it."""

from collections.abc import Callable

import anyio.abc


async def each_line(stream: anyio.abc.ByteReceiveStream, show: Callable[[bytes], None]) -> None:
    """Call `show` with each line of the stream as it comes, without its end; a last line with no end too, even when
    the reading is cancelled."""
    pending = b""
    try:
        async for chunk in stream:
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                show(line)
    finally:
        if pending:
            show(pending)
