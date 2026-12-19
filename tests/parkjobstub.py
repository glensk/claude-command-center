"""Shared ledger, drafts and setups of the park tests (``test_park*.py``)."""

from __future__ import annotations

import time
from typing import Any

import pytest
from bridgestub import fixture_screen

from command_center import usage
from command_center.input_ledger import LedgerSpec
from command_center.screenread import line_text, rule_rows
from command_center.store import Store

NOW = 1_700_000_000


LEDGER = LedgerSpec("attached_paste", "caller")


def _box_draft(name: str = "draft_one_line") -> str:
    """The masked draft text of a fixture's input box (the lines between the two rules)."""
    read = fixture_screen(name)
    rows = rule_rows(read)
    lines = [line_text(read.lines[y]) for y in range(rows[-2] + 1, rows[-1])]
    return " ".join(line.replace("\x00", " ").strip(" ❯") for line in lines).strip()


def _snapshot(
    *,
    five_hour: usage.Window | None = None,
    seven_day: usage.Window | None = None,
    oauth_fetched_at: int = NOW,
) -> usage.Usage:
    return usage.Usage(
        captured_at=NOW,
        five_hour=five_hour,
        seven_day=seven_day,
        oauth_fetched_at=oauth_fetched_at,
    )


# ---- grab mode (the q+p chord panel) --------------------------------------------


def _grab_setup(monkeypatch: pytest.MonkeyPatch, panel_text: str | None) -> list[str]:
    from command_center import parkpanel, peek

    notified: list[str] = []
    monkeypatch.setattr(peek, "frontmost_iterm_uuid", lambda: None)
    monkeypatch.setattr(peek, "frontmost_iterm_cwd", lambda: "/tmp")
    monkeypatch.setattr(
        parkpanel, "capture_prompt", lambda header, initial="", poll=None: panel_text
    )
    monkeypatch.setattr(
        "command_center.notify.notify", lambda title, msg, channels: notified.append(title)
    )
    snap = _snapshot(five_hour=usage.Window(used_percentage=100.0, resets_at=NOW + 1200))
    monkeypatch.setattr(usage, "read_usage", lambda label: snap)
    monkeypatch.setattr(usage, "fetch_claude_usage", lambda label, now=None: None)
    monkeypatch.setattr(time, "time", lambda: NOW)
    return notified


# ---- attach mode (q+p over a LIVE Claude session tab) -----------------------------


def _attach_setup(monkeypatch: pytest.MonkeyPatch, panel_text: str | None) -> list[str]:
    """A live tracked session in the frontmost tab + a panel returning *panel_text*."""
    from types import SimpleNamespace

    from command_center import peek
    from command_center.adapters import claude as claude_adapter

    notified = _grab_setup(monkeypatch, panel_text)
    with Store() as store:
        store.ensure("live-1", cwd="/tmp")
        store.update_fields("live-1", iterm_session_id="w0t0p0:UUID-LIVE", aim="the aim")
    monkeypatch.setattr(peek, "frontmost_iterm_uuid", lambda: "UUID-LIVE")
    monkeypatch.setattr(peek, "_session_for_uuid", lambda store, uuid: store.get("live-1"))

    class _FakeAdapter:
        def discover(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(session_id="live-1", alive=True, kind="interactive")]

    monkeypatch.setattr(claude_adapter, "ClaudeAdapter", _FakeAdapter)
    return notified


def _input_rows() -> list[dict[str, Any]]:
    """Every ``inputs`` row (the tp#2170 ledger) of the default store, every column."""
    with Store() as store:
        cur = store.conn.execute("SELECT * FROM inputs ORDER BY rowid")
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
