"""Shared catalog, rollouts and loader of the ``test_codex_delegate*.py`` modules.

Its ``cic`` fixture reaches the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import ModuleType

import pytest
from seatfixture import rate_window, write_token_count

_FAKE_CATALOG = [
    {"slug": "gpt-5.6-sol", "visibility": "list", "default_reasoning_level": "medium"},
    {"slug": "gpt-5.5", "visibility": "list", "default_reasoning_level": "xhigh"},
    {"slug": "gpt-5.4", "visibility": "list", "default_reasoning_level": "medium"},
    {"slug": "codex-auto-review", "visibility": "hide", "default_reasoning_level": "medium"},
]


def _load_engine() -> ModuleType:
    import command_center.codex_in_claude as engine

    return engine


def _seat_auth(home: Path) -> None:
    """Give *home* the ``auth.json`` a seat needs to be MEASURABLE at all.

    ``quota._codex_seat_quota`` reports a home without one as UNKNOWN ("no auth.json"),
    and since the seat routing landed (tp#212) an UNKNOWN seat is skipped by a write run
    and by ``--headroom``. Every fixture home that stands in for a real login therefore
    needs one.
    """
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text("{}", encoding="utf-8")


def _healthy_rollout(home: Path, *, now: int | None = None) -> None:
    """Leave a fresh, half-empty 5h + weekly reading in *home*'s rollouts.

    A write ``delegate`` refuses a seat whose weekly window is unmeasured (plan D5), so
    the tests that exercise the LAUNCH policy need a seat that is measurably fine.
    """
    now = int(time.time()) if now is None else now
    write_token_count(
        home / "sessions/2026/09/09/rollout-2026-09-09T10-00-00-fixture.jsonl",
        rate_window(10.0, now + 3600, 300),
        rate_window(20.0, now + 5 * 86400, 10080),
    )


@pytest.fixture()
def cic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The engine module, with config + Claude home pointed at tmp and the catalog faked.

    ``CLAUDE_CONFIG_DIR`` matters: ``set-model``/``set-effort`` re-stamp the model marker
    into the codex skill/command descriptions, and tests must never touch the real ones.
    ``CODEX_HOME`` matters too: ``codex_refusal`` scans the real rollout files for a
    recorded refusal, so without this a genuinely blocked seat on the developer's machine
    turns every headroom test's verdict into ``blocked``.
    """
    mod = _load_engine()
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    # A LOGGED-IN, measurable seat: the seat routing skips an unmeasured home in write
    # mode, so a fixture home with no auth.json / no windows would make every launch
    # test fail on routing instead of on the behaviour it is testing.
    _seat_auth(tmp_path / "codex")
    _healthy_rollout(tmp_path / "codex")
    monkeypatch.setattr(mod, "list_models", lambda **_: list(_FAKE_CATALOG))
    return mod


# --------------------------- quota parsing / headroom --------------------------- #
_HEADROOM_NOW = 2_000_000_000
