"""iTerm link hardening for the resident panel server (tp#70 S3b, D4/V16/R17).

Driven against a fake ``iterm2`` package so it runs headlessly: the real package keeps a
process-wide ``App`` singleton bound to the first connection (V16) and, on a 401, falls
back to an in-process AppleScript cookie request with no timeout (tp#90). These tests pin
that a reconnect gets ITS OWN app object, that the cookie is in ``os.environ`` only for
the connect (success / 401 / timeout / exception), that the package can never
authenticate by itself, and that child processes never see the credentials.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import types
from typing import Any

import pytest
from conftest import _FakeIterm, install_fake_iterm2

from command_center import iterm_api, iterm_conn


async def _conn(n: int) -> str:
    return f"conn-{n}"


def _cookie_link(cookie: tuple[str, str] | None = ("c00kie", "k3y")) -> Any:
    return iterm_api.CookieItermLink(running=lambda: True, cookie=lambda: cookie)


def test_second_connection_gets_its_own_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """V16: after a drop, the reconnect's app is bound to the NEW connection."""
    install_fake_iterm2(monkeypatch, _conn)
    for link in (iterm_api.ItermLink(), _cookie_link()):
        connect = link.reconnect if isinstance(link, iterm_api.CookieItermLink) else link.ensure
        assert asyncio.run(connect()) is True
        first = link._app  # pylint: disable=protected-access
        asyncio.run(link.drop())
        connect = link.reconnect if isinstance(link, iterm_api.CookieItermLink) else link.ensure
        assert asyncio.run(connect()) is True
        second = link._app  # pylint: disable=protected-access
        assert second is not first
        assert second.connection == link._connection  # pylint: disable=protected-access


def test_cookie_is_in_env_only_during_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    state = install_fake_iterm2(monkeypatch, _conn)
    link = _cookie_link()
    assert asyncio.run(link.reconnect()) is True
    assert state.env_seen == [("c00kie", "k3y")]
    assert not any(name in os.environ for name in iterm_api.AUTH_ENV)


def test_env_removed_after_401_and_package_never_authenticates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected cookie fails the connect — no in-process AppleScript fallback."""
    state = install_fake_iterm2(monkeypatch, _conn)
    link = _cookie_link(("stale", "k"))
    assert asyncio.run(link.reconnect()) is False
    assert state.auth_calls == 0  # the package's own authenticate was replaced
    assert not any(name in os.environ for name in iterm_api.AUTH_ENV)
    assert sys.modules["iterm2.auth"].authenticate.__name__ == "_authenticate"  # restored


def test_env_removed_after_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(_n: int) -> str:
        raise OSError("socket gone")

    install_fake_iterm2(monkeypatch, _boom)
    assert asyncio.run(_cookie_link().reconnect()) is False
    assert not any(name in os.environ for name in iterm_api.AUTH_ENV)


def test_env_removed_after_timeout_via_link_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """A wedged connect is cancelled at the bound; the cookie does not linger."""

    async def _hang(_n: int) -> str:
        await asyncio.sleep(30)
        return "never"

    install_fake_iterm2(monkeypatch, _hang)
    thread = iterm_api.LinkThread(_cookie_link())
    try:
        start = time.monotonic()
        assert thread.call(lambda link: link.reconnect(), timeout=0.2) is None
        assert time.monotonic() - start < 2.0
        deadline = time.monotonic() + 2.0
        while any(n in os.environ for n in iterm_api.AUTH_ENV) and time.monotonic() < deadline:
            time.sleep(0.01)  # cancellation unwinds the context manager on the loop thread
        assert not any(name in os.environ for name in iterm_api.AUTH_ENV)
    finally:
        thread.stop()


def test_no_connect_when_iterm_absent_or_no_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    state = install_fake_iterm2(monkeypatch, _conn)
    absent = iterm_api.CookieItermLink(running=lambda: False, cookie=lambda: ("c", "k"))
    assert asyncio.run(absent.reconnect()) is False
    assert asyncio.run(_cookie_link(None).reconnect()) is False
    assert state.connects == 0


def test_link_thread_returns_results(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_iterm2(monkeypatch, _conn)
    thread = iterm_api.LinkThread(_cookie_link())
    try:
        assert thread.call(lambda link: link.reconnect(), timeout=2.0) is True
    finally:
        thread.stop()


def test_child_env_never_carries_the_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ITERM2_COOKIE", "secret")
    monkeypatch.setenv("ITERM2_KEY", "secret-key")
    env = iterm_api.strip_auth_env()
    assert "ITERM2_COOKIE" not in env and "ITERM2_KEY" not in env
    out = subprocess.run(
        ["/usr/bin/env"], env=env, capture_output=True, text=True, check=True
    ).stdout
    assert "ITERM2_" not in out
    assert iterm_api.strip_auth_env({"A": "1", "ITERM2_KEY": "x"}) == {"A": "1"}


def test_fetch_cookie_parses_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import terminal

    seen: dict[str, Any] = {}

    def _fake(script: str, timeout: float = 10) -> str | None:
        seen.update(script=script, timeout=timeout)
        return "abc def\n"

    monkeypatch.setattr(terminal, "_osascript", _fake)
    assert iterm_api.fetch_cookie() == ("abc", "def")
    assert seen["timeout"] == iterm_api.COOKIE_TIMEOUT_SEC
    assert "request cookie and key" in seen["script"]
    monkeypatch.setattr(terminal, "_osascript", lambda *_a, **_k: None)
    assert iterm_api.fetch_cookie() is None


def test_cookie_link_ops_never_connect_implicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the server's probe reconnects; a resolver's op on a dropped link degrades."""
    state = install_fake_iterm2(monkeypatch, _conn)
    link = _cookie_link()
    assert asyncio.run(link.current_session_uuid()) is None
    assert asyncio.run(link.session_variable("UUID", "path")) is None
    assert state.connects == 0


# --------------------------------------------------------------------------- #
# tp#1876 B2: a dropped link closes ITS connection, and only its own.
# --------------------------------------------------------------------------- #
class _Socket:
    """A fake websocket that records its close."""

    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class _Conn:
    """A fake ``iterm2.Connection``: a websocket, a reader future and a reply list."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.websocket = _Socket()
        setattr(self, iterm_conn.RECEIVERS_ATTR, [])
        setattr(self, iterm_conn.DISPATCH_ATTR, asyncio.get_running_loop().create_future())

    async def rpc(self) -> str:
        """An RPC: a reply future only the (fake) reader would resolve."""
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        getattr(self, iterm_conn.RECEIVERS_ATTR).append((lambda _m: True, future))
        return await future


async def _fake_conn(n: int) -> _Conn:
    return _Conn(n)


def _spy_close(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, str]]]:
    """Record every ``iterm_conn.close_connection`` call (and the iTerm env at that time)."""
    calls: list[tuple[Any, dict[str, str]]] = []
    real = iterm_conn.close_connection

    async def _spy(connection: Any) -> None:
        calls.append(
            (connection, {k: os.environ[k] for k in iterm_api.AUTH_ENV if k in os.environ})
        )
        await real(connection)

    monkeypatch.setattr(iterm_conn, "close_connection", _spy)
    return calls


def test_failing_op_closes_its_connection_once(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_iterm2(monkeypatch, _fake_conn)
    calls = _spy_close(monkeypatch)
    link = iterm_api.ItermLink()

    async def _go() -> Any:
        assert await link.ensure()
        conn = link._connection  # pylint: disable=protected-access
        link._app.async_refresh_focus = _raise  # pylint: disable=protected-access
        assert await link.current_session_uuid() is None
        return conn

    async def _raise() -> None:
        raise OSError("rpc failed")

    conn = asyncio.run(_go())
    assert [c for c, _env in calls] == [conn]
    assert conn.websocket.closed == 1
    assert not link.ready


def test_late_drop_of_an_old_connection_spares_the_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_iterm2(monkeypatch, _fake_conn)
    calls = _spy_close(monkeypatch)
    link = iterm_api.ItermLink()

    async def _go() -> tuple[Any, Any]:
        assert await link.ensure()
        first = link._connection  # pylint: disable=protected-access
        await link._drop(first)  # pylint: disable=protected-access
        assert await link.ensure()
        second = link._connection  # pylint: disable=protected-access
        await link._drop(first)  # pylint: disable=protected-access  # a late failure on conn-1
        return first, second

    first, second = asyncio.run(_go())
    assert second is not first
    assert link.ready and link._connection is second  # pylint: disable=protected-access
    assert [c for c, _env in calls] == [first]
    assert second.websocket.closed == 0


def test_a_concurrent_op_degrades_instead_of_hanging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Op A waits on conn-1 while op B fails on it: B's close fails A's reply future."""
    install_fake_iterm2(monkeypatch, _fake_conn)
    link = iterm_api.ItermLink()

    async def _go() -> tuple[Any, Any]:
        assert await link.ensure()
        conn = link._connection  # pylint: disable=protected-access
        app = link._app  # pylint: disable=protected-access
        session = types.SimpleNamespace(async_get_variable=lambda _name: conn.rpc())
        app.get_session_by_id = lambda _uuid: session

        async def _fail() -> None:
            raise OSError("rpc failed")

        app.async_refresh_focus = _fail
        op_a = asyncio.ensure_future(link.session_variable("UUID", "path"))
        await asyncio.sleep(0)  # A registers its reply future
        assert getattr(conn, iterm_conn.RECEIVERS_ATTR)
        op_b = await link.current_session_uuid()
        return op_b, await asyncio.wait_for(op_a, 2)

    start = time.monotonic()
    assert asyncio.run(_go()) == (None, None)
    assert time.monotonic() - start < 2.0
    assert not link.ready


def test_bind_failure_closes_the_connection_outside_the_cookie_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = install_fake_iterm2(monkeypatch, _fake_conn)
    calls = _spy_close(monkeypatch)

    async def _no_app(_connection: Any, create_if_needed: bool = True) -> Any:
        del create_if_needed
        raise OSError("no app")

    monkeypatch.setattr(sys.modules["iterm2"], "async_get_app", _no_app)
    link = _cookie_link()
    assert asyncio.run(link.reconnect()) is False
    assert state.connects == 1 and len(calls) == 1
    conn, env_at_close = calls[0]
    assert conn.websocket.closed == 1
    assert env_at_close == {}  # the cookie was gone before the close ran
    assert not link.ready


def test_concurrent_ensures_connect_once(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _slow(n: int) -> _Conn:
        await asyncio.sleep(0.05)
        return _Conn(n)

    state = install_fake_iterm2(monkeypatch, _slow)
    link = iterm_api.ItermLink()

    async def _go() -> list[bool]:
        return list(await asyncio.gather(link.ensure(), link.ensure()))

    assert asyncio.run(_go()) == [True, True]
    assert state.connects == 1


def test_real_socket_closes_cleanly_after_a_failing_op(
    fake_iterm: _FakeIterm, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    import gc  # pylint: disable=import-outside-toplevel

    import iterm2  # pylint: disable=import-outside-toplevel

    async def _refresh_fails() -> None:
        raise OSError("rpc failed")

    async def _get_app(connection: Any, create_if_needed: bool = True) -> Any:
        del create_if_needed
        return types.SimpleNamespace(connection=connection, async_refresh_focus=_refresh_fails)

    monkeypatch.setattr(iterm2, "async_get_app", _get_app)
    link = iterm_api.ItermLink()

    async def _go() -> None:
        assert await link.ensure()
        assert await link.current_session_uuid() is None

    asyncio.run(_go())
    gc.collect()
    assert fake_iterm.done.wait(5)
    assert fake_iterm.closes == [1000]
    assert not link.ready
    assert "never retrieved" not in capfd.readouterr().err
