"""A fake iTerm Python API server behind the ``fake_iterm`` fixture of conftest."""

from __future__ import annotations

import os
import sys
import threading
import types
from typing import Any

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import ServerConnection, serve


# --------------------------------------------------------------------------- #
# A fake iTerm2 websocket server for the real ``iterm2.Connection`` (tp#1875, shared since
# tp#1876 B1). No real iTerm is reached.
# --------------------------------------------------------------------------- #
class _FakeIterm:
    """A websocket server that answers nothing and records how each client left."""

    def __init__(self) -> None:
        self.closes: list[int | None] = []
        self.done = threading.Event()
        self._server = serve(self._handler, "127.0.0.1", 0)
        self.port = int(self._server.socket.getsockname()[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _handler(self, ws: ServerConnection) -> None:
        try:
            for _message in ws:
                pass
        except ConnectionClosed:
            pass
        self.closes.append(ws.close_code)
        self.done.set()

    def stop(self) -> None:
        self._server.shutdown()
        self._thread.join(timeout=5)


# --------------------------------------------------------------------------- #
# A fake ``iterm2`` package (no socket) for ``iterm_api`` link tests (tp#70, shared since
# tp#1876 B2 by test_iterm_link.py and test_tabsymbol.py).
# --------------------------------------------------------------------------- #
class _AuthError(Exception):
    pass


def install_fake_iterm2(monkeypatch: pytest.MonkeyPatch, connect: Any) -> types.SimpleNamespace:
    """Install a minimal fake ``iterm2`` whose App singleton mimics the real one."""
    state = types.SimpleNamespace(instance=None, connects=0, env_seen=[], auth_calls=0)

    auth = types.ModuleType("iterm2.auth")
    auth.AuthenticationException = _AuthError  # type: ignore[attr-defined]

    def _authenticate(*_a: object, **_k: object) -> bool:
        state.auth_calls += 1
        return True

    auth.authenticate = _authenticate  # type: ignore[attr-defined]

    app_mod = types.ModuleType("iterm2.app")

    def _invalidate() -> None:
        state.instance = None

    app_mod.invalidate_app = _invalidate  # type: ignore[attr-defined]

    class _Connection:
        @staticmethod
        async def async_create() -> Any:
            state.connects += 1
            state.env_seen.append((os.environ.get("ITERM2_COOKIE"), os.environ.get("ITERM2_KEY")))
            # The real package calls auth.authenticate() when no cookie works.
            if os.environ.get("ITERM2_COOKIE") == "stale":
                try:
                    auth.authenticate(True)
                except _AuthError as exc:
                    raise ConnectionRefusedError("401") from exc
            return await connect(state.connects)

    async def _get_app(connection: Any, create_if_needed: bool = True) -> Any:
        del create_if_needed
        if state.instance is None:
            state.instance = types.SimpleNamespace(connection=connection)
        return state.instance

    pkg = types.ModuleType("iterm2")
    pkg.auth = auth  # type: ignore[attr-defined]
    pkg.app = app_mod  # type: ignore[attr-defined]
    pkg.Connection = _Connection  # type: ignore[attr-defined]
    pkg.async_get_app = _get_app  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "iterm2", pkg)
    monkeypatch.setitem(sys.modules, "iterm2.auth", auth)
    monkeypatch.setitem(sys.modules, "iterm2.app", app_mod)
    for name in ("ITERM2_COOKIE", "ITERM2_KEY"):
        monkeypatch.delenv(name, raising=False)
    return state
