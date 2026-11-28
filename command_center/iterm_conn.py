#!/usr/bin/env python3
"""One-shot iTerm2 Python-API connections that close cleanly (tp#1875).

Every short-lived Python-API call in :mod:`command_center.terminal` and
:mod:`command_center.snapshot` connects through :func:`open_connection`. The module imports
nothing of ccc's own, so both can use it without an import cycle; the resident link lives
in :mod:`command_center.iterm_api`.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # shim first

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

#: How long :func:`close_connection` waits for iTerm's close frame. The ``iterm2`` package
#: opens its socket with ``close_timeout=0``, which ends every close as "no close frame
#: received"; iTerm answers a local close in milliseconds.
CLOSE_TIMEOUT_SEC = 1.0
#: The package's private name for the reader task ``Connection.async_create`` starts.
DISPATCH_ATTR = "_Connection__dispatch_forever_future"
#: The package's private name for its pending-reply list: ``(match_func, future)`` pairs
#: that only the reader resolves (``Connection.async_dispatch_until_id``).
RECEIVERS_ATTR = "_Connection__receivers"


async def close_connection(connection: Any) -> None:
    """Close a one-shot ``iterm2`` connection with a full close handshake, raising nothing.

    ``Connection.async_create`` leaves a reader task parked in ``websocket.recv()``;
    closing the socket under it makes ``recv`` raise ``ConnectionClosedError``, which the
    package prints as a traceback. So the reader is cancelled and awaited first (the
    package swallows its ``CancelledError``; ``asyncio.wait`` never re-raises it into the
    caller), a reader that already died has its exception retrieved (no "never retrieved"
    log), every reply future still pending fails with :class:`ConnectionError` (only the
    reader resolves them, so a concurrent RPC would hang), and only then is the socket
    closed, bounded by :data:`CLOSE_TIMEOUT_SEC` as a whole (a legacy ``close()`` can take
    several close timeouts); on a timeout or error the transport is aborted. A connection
    without these attributes (a test fake) is closed as far as it has them.
    """
    reader = getattr(connection, DISPATCH_ATTR, None)
    if isinstance(reader, asyncio.Future):
        if not reader.done():
            reader.cancel()
            await asyncio.wait({reader})
        if not reader.cancelled():
            reader.exception()
    _fail_receivers(connection)
    websocket = getattr(connection, "websocket", None)
    if websocket is None:
        return
    try:
        if hasattr(websocket, "close_timeout"):
            websocket.close_timeout = CLOSE_TIMEOUT_SEC
        await asyncio.wait_for(websocket.close(), CLOSE_TIMEOUT_SEC)
    except Exception:  # pylint: disable=broad-exception-caught  # a close never raises
        transport = getattr(websocket, "transport", None)
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.abort()


def _fail_receivers(connection: Any) -> None:
    """Fail every reply future still waiting on *connection*'s (now stopped) reader.

    Only the reader resolves them, so a coroutine awaiting an RPC on a closed connection
    would otherwise hang forever; it gets a :class:`ConnectionError` instead.
    """
    receivers = getattr(connection, RECEIVERS_ATTR, None)
    if not isinstance(receivers, list):
        return
    for entry in list(receivers):
        future = entry[1] if isinstance(entry, tuple) and len(entry) == 2 else None
        if isinstance(future, asyncio.Future) and not future.done():
            future.set_exception(ConnectionError("iTerm2 connection closed"))


@contextlib.asynccontextmanager
async def open_connection(iterm2: Any, timeout: float) -> AsyncIterator[Any]:
    """A fresh ``iterm2`` connection (connect bounded by *timeout*), closed on exit.

    The connection is closed by :func:`close_connection` on success, exception and
    cancellation alike, so no call leaves a socket to ``asyncio.run``'s teardown.
    """
    connection = await asyncio.wait_for(iterm2.Connection.async_create(), timeout=timeout)
    try:
        yield connection
    finally:
        await close_connection(connection)
