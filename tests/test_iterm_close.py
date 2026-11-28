"""One-shot iTerm2 connections close cleanly (tp#1875).

A fake iTerm2 websocket server on 127.0.0.1 and the REAL ``iterm2.Connection`` with its
real reader task, connected the way the package connects (``close_timeout=0``): closing
the socket under the reader printed ``ConnectionClosedError: sent 1000 (OK); no close
frame received`` on every channel probe. No real iTerm is reached.
"""

# pylint: disable=protected-access  # the package's reader loop is private
from __future__ import annotations

import asyncio
import time
from typing import Any

import iterm2
import pytest
from conftest import _FakeIterm

from command_center import iterm_conn, terminal


def test_the_package_still_names_its_reader_task() -> None:
    """``close_connection`` reaches the reader by the package's private name; pin it."""
    assert hasattr(iterm2.Connection(), iterm_conn.DISPATCH_ATTR)


def test_the_package_still_names_its_receivers() -> None:
    """``close_connection`` fails pending replies by the package's private name; pin it."""
    assert isinstance(getattr(iterm2.Connection(), iterm_conn.RECEIVERS_ATTR), list)


@pytest.mark.real_channel_probe
def test_channel_probe_closes_without_a_traceback(
    fake_iterm: _FakeIterm, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(terminal, "_iterm_api_auth_is_tcc_free", lambda: True)
    monkeypatch.setattr(terminal, "_iterm_reachable_by_apple_event", lambda timeout=5: True)
    # The connect the probe child runs (tp#2698), in-process so the fake server is reached.
    assert terminal._python_api_connect() == ""
    assert fake_iterm.done.wait(5)
    assert fake_iterm.closes == [1000]  # the server saw the client's normal close
    err = capfd.readouterr().err
    assert "Traceback" not in err and "ConnectionClosed" not in err and "never retrieved" not in err


def test_open_connection_closes_on_an_exception_too(
    fake_iterm: _FakeIterm, capfd: pytest.CaptureFixture[str]
) -> None:
    opened: list[Any] = []

    async def _go() -> None:
        async with iterm_conn.open_connection(iterm2, 5) as conn:
            opened.append(conn)
            raise RuntimeError("the work failed")

    with pytest.raises(RuntimeError, match="the work failed"):
        asyncio.run(_go())
    assert fake_iterm.done.wait(5)
    assert fake_iterm.closes == [1000]
    # The handshake completed: iTerm's close frame arrived inside CLOSE_TIMEOUT_SEC.
    assert opened[0].websocket.close_rcvd is not None
    assert "Traceback" not in capfd.readouterr().err


def test_close_connection_retrieves_a_dead_reader(capfd: pytest.CaptureFixture[str]) -> None:
    """A reader that already died (iTerm dropped the socket) is not re-raised or re-logged."""
    closed: list[float] = []

    class _Socket:
        close_timeout = 0.0

        async def close(self) -> None:
            closed.append(self.close_timeout)
            raise OSError("socket already gone")  # swallowed: the work is done

    async def _go() -> None:
        async def _died() -> None:
            raise ConnectionError("iTerm went away")

        conn = type("Conn", (), {})()
        reader = asyncio.ensure_future(_died())
        await asyncio.wait({reader})
        setattr(conn, iterm_conn.DISPATCH_ATTR, reader)
        conn.websocket = _Socket()
        await iterm_conn.close_connection(conn)

    asyncio.run(_go())
    assert closed == [iterm_conn.CLOSE_TIMEOUT_SEC]
    assert "never retrieved" not in capfd.readouterr().err


def test_close_connection_tolerates_a_bare_fake() -> None:
    """Test fakes (``object()``, a ``websocket``-only stub) close as far as they can."""

    async def _go() -> None:
        await iterm_conn.close_connection(object())
        await iterm_conn.close_connection(type("Conn", (), {"websocket": None})())

    asyncio.run(_go())


def test_close_connection_fails_a_pending_reply(fake_iterm: _FakeIterm) -> None:
    """An RPC waiting on the closed connection raises instead of hanging (tp#1876 B1)."""
    raised: list[BaseException] = []

    async def _go() -> None:
        conn = await iterm2.Connection.async_create()
        waiter = asyncio.ensure_future(conn.async_dispatch_until_id(4711))
        await asyncio.sleep(0)  # the waiter registers its reply future
        assert getattr(conn, iterm_conn.RECEIVERS_ATTR)
        await iterm_conn.close_connection(conn)
        try:
            await asyncio.wait_for(waiter, 2)
        except ConnectionError as exc:
            raised.append(exc)

    asyncio.run(_go())
    assert len(raised) == 1 and "closed" in str(raised[0])
    assert fake_iterm.done.wait(5)


def test_close_connection_bounds_a_hung_close() -> None:
    """A ``close()`` that never returns is cut off at CLOSE_TIMEOUT_SEC; the transport aborts."""
    aborted: list[bool] = []

    class _Transport:
        def abort(self) -> None:
            aborted.append(True)

    class _Socket:
        close_timeout = 0.0
        transport = _Transport()

        async def close(self) -> None:
            await asyncio.Event().wait()  # iTerm never answers

    conn = type("Conn", (), {"websocket": _Socket()})()
    started = time.monotonic()
    asyncio.run(iterm_conn.close_connection(conn))
    assert time.monotonic() - started < iterm_conn.CLOSE_TIMEOUT_SEC + 0.5
    assert aborted == [True]
