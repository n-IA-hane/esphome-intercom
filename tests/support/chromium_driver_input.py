"""Keep synchronous Playwright events moving while a command pipe is idle."""

import os
import select


def input_lines(page, stream, *, idle_ms=20, max_pending_bytes=4 * 1024 * 1024):
    """Yield complete UTF-8 lines without blocking the Playwright owner thread.

    These drivers own an unread stdin pipe. Using readline after select could
    still block on a partial line and leave CDP startup acknowledgements paused.
    """
    descriptor = stream.fileno()
    pending = bytearray()
    while True:
        while (boundary := pending.find(b"\n")) >= 0:
            line = bytes(pending[:boundary + 1])
            del pending[:boundary + 1]
            yield line.decode("utf-8")
        if not select.select([descriptor], [], [], 0)[0]:
            page.wait_for_timeout(idle_ms)
            continue
        chunk = os.read(descriptor, 65536)
        if not chunk:
            if pending:
                raise ValueError("The Chromium command pipe ended within a JSON line")
            return
        pending.extend(chunk)
        if len(pending) > max_pending_bytes:
            raise ValueError("The Chromium command line exceeds its bounded input buffer")
