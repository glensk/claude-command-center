"""Usage snapshots.

The Claude OAuth usage fetch, its authority guard, backoff and Codex refusals.
"""

from __future__ import annotations

import json
import urllib.request
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path

import pytest
from rich.cells import cell_len
from usagestub import (
    _CODEX_PREMIUM_DEPLETED,
    _CODEX_RATE_LIMITS,
    _NOW,
    _FakeOAuthResp,
    _write_codex_rollout,
)

from command_center import usage

# --- Claude OAuth usage endpoint (authoritative fetch) --------------------------

# A real OAuth /usage response sample (verified live, private account): top-level
# five_hour/seven_day carry `utilization` + ISO `resets_at`; a model-scoped weekly
# limits[] entry is present but not read.
_OAUTH_SCOPED_LIMIT: dict = {
    "kind": "weekly_scoped",
    "group": "weekly",
    "percent": 42,
    "resets_at": "2026-07-15T14:59:59+00:00",
    "scope": {"model": {"id": None, "display_name": "Opus"}, "surface": None},
}


_OAUTH_USAGE: dict = {
    "five_hour": {"utilization": 3.0, "resets_at": "2026-07-10T10:49:59.649242+00:00"},
    "seven_day": {"utilization": 3.0, "resets_at": "2026-07-11T14:59:59.649292+00:00"},
    "limits": [
        {
            "kind": "session",
            "group": "session",
            "percent": 3,
            "resets_at": "2026-07-10T10:49:59+00:00",
        },
        {
            "kind": "weekly_all",
            "group": "weekly",
            "percent": 3,
            "resets_at": "2026-07-11T14:59:59+00:00",
        },
        _OAUTH_SCOPED_LIMIT,
    ],
}


def _seed_snapshot(account: str, payload: dict) -> None:
    """Write a raw usage-cache JSON (with the account's config_dir_hash) directly."""
    path = usage._usage_path(account)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(payload)
    payload.setdefault("config_dir_hash", usage._account_hash(account))
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_parse_oauth_usage_sample() -> None:
    snap = usage._parse_oauth_usage(_OAUTH_USAGE, _NOW)
    assert snap is not None
    assert snap.captured_at == _NOW
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 3.0
    assert snap.seven_day is not None and snap.seven_day.used_percentage == 3.0
    # ISO resets_at parsed to int epoch (2026-07-11T14:59:59.649292Z, fraction dropped).
    assert snap.seven_day.resets_at == int(
        datetime(2026, 7, 11, 14, 59, 59, tzinfo=UTC).timestamp()
    )


def test_parse_oauth_usage_malformed_is_none() -> None:
    assert usage._parse_oauth_usage("not a dict", _NOW) is None
    assert usage._parse_oauth_usage({"limits": []}, _NOW) is None  # no main window
    # A body with only a model-scoped limits[] entry (no main windows) is still None.
    assert (
        usage._parse_oauth_usage(
            {"limits": [_OAUTH_USAGE["limits"][2]]},
            _NOW,
        )
        is None
    )


def test_old_snapshot_with_fable_week_loads_and_oauth_fetched_at_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A snapshot written before the retired ``fable_week`` window was dropped still loads.

    The stale key is ignored on read, dropped by the next statusline write, and the
    OAuth-only ``oauth_fetched_at`` survives that write verbatim.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    reset_week = _NOW + 5 * 86400
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "five_hour": {"used_percentage": 10, "resets_at": _NOW + 3600},
            "seven_day": {"used_percentage": 20, "resets_at": reset_week},
            "fable_week": {"used_percentage": 42, "resets_at": _NOW + 9 * 86400},
            "oauth_fetched_at": _NOW,
        },
    )
    snap = usage.read_usage()
    assert snap is not None
    assert snap.seven_day is not None and snap.seven_day.used_percentage == 20
    assert snap.oauth_fetched_at == _NOW
    assert usage.oauth_fetched_at() == _NOW

    # A statusline write with the SAME windows (higher pct) must NOT drop oauth_fetched_at.
    statusline = {
        "five_hour": {"used_percentage": 12, "resets_at": _NOW + 3600},
        "seven_day": {"used_percentage": 25, "resets_at": reset_week},
    }
    assert usage.write_usage(statusline, now=_NOW + 5) is True
    back = usage.read_usage()
    assert back is not None
    data = json.loads(usage._usage_path("private").read_text(encoding="utf-8"))
    assert "fable_week" not in data  # the retired key is not written back
    assert back.seven_day is not None and back.seven_day.used_percentage == 25  # merged up
    assert usage.oauth_fetched_at() == _NOW  # preserved verbatim


def test_authority_guard_rejects_later_reset_while_oauth_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh oauth stamp + live stored window + incoming LATER reset → stored kept."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    stored_reset = _NOW + 5 * 86400
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "seven_day": {"used_percentage": 20, "resets_at": stored_reset},
            "oauth_fetched_at": _NOW,  # fresh (< _OAUTH_AUTHORITY_SEC)
        },
    )
    # A long-idle session replays a pre-rebase (further-future) boundary.
    incoming = {"seven_day": {"used_percentage": 99, "resets_at": _NOW + 9 * 86400}}
    assert usage.write_usage(incoming, now=_NOW + 10) is True
    snap = usage.read_usage()
    assert snap is not None and snap.seven_day is not None
    assert snap.seven_day.resets_at == stored_reset  # stale later boundary rejected
    assert snap.seven_day.used_percentage == 20


def test_authority_guard_rejects_stale_payload_same_reset_higher_pct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh oauth stamp + a STALE payload (dead own 5h window) → same-reset 84% replay rejected.

    A model rollout recalibrated the weekly percentage DOWN at the SAME boundary
    (84% → 3%); a >5h-idle session replaying 84% must not beat the fresh OAuth 3%.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    reset_week = _NOW + 5 * 86400
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "seven_day": {"used_percentage": 3, "resets_at": reset_week},
            "oauth_fetched_at": _NOW,  # fresh
        },
    )
    incoming = {
        "five_hour": {"used_percentage": 44, "resets_at": _NOW - 60000},  # dead → stale payload
        "seven_day": {"used_percentage": 84, "resets_at": reset_week},  # same boundary, replay
    }
    assert usage.write_usage(incoming, now=_NOW + 10) is True
    snap = usage.read_usage()
    assert snap is not None and snap.seven_day is not None
    assert snap.seven_day.used_percentage == 3  # stale replay rejected
    assert snap.five_hour is None  # the dead incoming window never survives anyway


def test_authority_guard_live_payload_same_reset_rise_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ACTIVE session's same-reset increase still wins under fresh authority (fast path)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    reset_week = _NOW + 5 * 86400
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "five_hour": {"used_percentage": 3, "resets_at": _NOW + 3600},
            "seven_day": {"used_percentage": 3, "resets_at": reset_week},
            "oauth_fetched_at": _NOW,  # fresh
        },
    )
    incoming = {
        "five_hour": {"used_percentage": 5, "resets_at": _NOW + 3600},  # live → active payload
        "seven_day": {"used_percentage": 4, "resets_at": reset_week},
    }
    assert usage.write_usage(incoming, now=_NOW + 10) is True
    snap = usage.read_usage()
    assert snap is not None and snap.five_hour is not None and snap.seven_day is not None
    assert snap.five_hour.used_percentage == 5  # fast path preserved
    assert snap.seven_day.used_percentage == 4


def test_authority_guard_stale_oauth_adopts_later_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale oauth stamp (> _OAUTH_AUTHORITY_SEC) → the old later-reset-wins behaviour."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    stored_reset = _NOW + 5 * 86400
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "seven_day": {"used_percentage": 20, "resets_at": stored_reset},
            "oauth_fetched_at": _NOW - usage._OAUTH_AUTHORITY_SEC - 100,  # stale
        },
    )
    incoming = {"seven_day": {"used_percentage": 5, "resets_at": _NOW + 9 * 86400}}
    assert usage.write_usage(incoming, now=_NOW + 10) is True
    snap = usage.read_usage()
    assert snap is not None and snap.seven_day is not None
    assert snap.seven_day.resets_at == _NOW + 9 * 86400  # later reset adopted


def test_authority_guard_dead_stored_window_adopts_incoming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead stored window (reset already passed) never blocks the incoming one."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "seven_day": {"used_percentage": 90, "resets_at": _NOW - 10},  # dead
            "oauth_fetched_at": _NOW,  # fresh, but the stored window is dead
        },
    )
    incoming = {"seven_day": {"used_percentage": 3, "resets_at": _NOW + 9 * 86400}}
    assert usage.write_usage(incoming, now=_NOW + 10) is True
    snap = usage.read_usage()
    assert snap is not None and snap.seven_day is not None
    assert snap.seven_day.resets_at == _NOW + 9 * 86400
    assert snap.seven_day.used_percentage == 3


def test_claude_usage_stale_keyed_on_oauth_fetched_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert usage.claude_usage_stale("private", 600, now=_NOW) is True  # no cache yet
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "five_hour": {"used_percentage": 3, "resets_at": _NOW + 3600},
            "oauth_fetched_at": _NOW,
        },
    )
    assert usage.claude_usage_stale("private", 600, now=_NOW + 500) is False
    assert usage.claude_usage_stale("private", 600, now=_NOW + 601) is True
    # A statusline write bumps captured_at but NOT oauth_fetched_at → still stale.
    usage.write_usage(
        {"five_hour": {"used_percentage": 4, "resets_at": _NOW + 3600}}, now=_NOW + 601
    )
    assert usage.claude_usage_stale("private", 600, now=_NOW + 602) is True


def _oauth_hdrs(retry_after: str) -> Message:
    """A minimal headers object with a ``retry-after`` field (like HTTPError.headers)."""
    hdrs = Message()
    hdrs["retry-after"] = retry_after
    return hdrs


def test_get_oauth_usage_body_large_retry_after_returns_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 with a large Retry-After surfaces ``(None, retry_after)`` to the caller."""

    def _raise(*_a: object, **_k: object) -> object:
        raise usage.urllib.error.HTTPError(
            usage._OAUTH_USAGE_URL, 429, "Too Many Requests", _oauth_hdrs("3357"), None
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise)
    body, retry = usage._get_oauth_usage_body("tok")
    assert body is None
    assert retry == 3357


def test_get_oauth_usage_body_small_retry_after_sleeps_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A small (≤10 s) Retry-After is slept off and retried ONCE → ``(body, 0)``."""
    calls = {"n": 0}

    def _urlopen(*_a: object, **_k: object) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise usage.urllib.error.HTTPError(
                usage._OAUTH_USAGE_URL, 429, "rate", _oauth_hdrs("2"), None
            )
        return _FakeOAuthResp(b'{"ok": true}')

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(usage.time, "sleep", lambda _s: None)  # never actually sleep
    body, retry = usage._get_oauth_usage_body("tok")
    assert body == '{"ok": true}'
    assert retry == 0
    assert calls["n"] == 2  # retried once after the small backoff


def test_fetch_claude_usage_429_backoff_persists_and_preserves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large-Retry-After 429 returns None and stamps oauth_backoff_until, keeping fields."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "five_hour": {"used_percentage": 10, "resets_at": _NOW + 3600},
            "seven_day": {"used_percentage": 20, "resets_at": _NOW + 5 * 86400},
            "oauth_fetched_at": _NOW,
        },
    )
    monkeypatch.setattr(usage, "_keychain_oauth_token", lambda _account: "tok")
    monkeypatch.setattr(usage, "_get_oauth_usage_body", lambda _token: (None, 3357))
    assert usage.fetch_claude_usage("private", now=_NOW + 100) is None
    data = json.loads(usage._usage_path("private").read_text(encoding="utf-8"))
    # The backoff is now + retry_after (uncapped here), and every other field survived.
    assert data["oauth_backoff_until"] == _NOW + 100 + 3357
    assert data["five_hour"]["used_percentage"] == 10
    assert data["seven_day"]["used_percentage"] == 20
    assert data["oauth_fetched_at"] == _NOW
    assert data["captured_at"] == _NOW
    assert usage.oauth_backoff_until() == _NOW + 100 + 3357


def test_fetch_claude_usage_backoff_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A huge Retry-After is capped at now + _OAUTH_BACKOFF_CAP_SEC (writes a fresh cache)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(usage, "_keychain_oauth_token", lambda _account: "tok")
    monkeypatch.setattr(usage, "_get_oauth_usage_body", lambda _token: (None, 999999))
    assert usage.fetch_claude_usage("private", now=_NOW) is None
    assert usage.oauth_backoff_until() == _NOW + usage._OAUTH_BACKOFF_CAP_SEC
    assert usage._OAUTH_BACKOFF_CAP_SEC == 7200


def test_fetch_claude_usage_success_clears_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful fetch writes a payload with no backoff key → the backoff is cleared."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed_snapshot("private", {"captured_at": _NOW, "oauth_backoff_until": _NOW + 3600})
    monkeypatch.setattr(usage, "_keychain_oauth_token", lambda _account: "tok")
    monkeypatch.setattr(
        usage, "_get_oauth_usage_body", lambda _token: (json.dumps(_OAUTH_USAGE), 0)
    )
    snap = usage.fetch_claude_usage("private", now=_NOW + 50)
    assert snap is not None
    assert snap.oauth_fetched_at == _NOW + 50  # the snapshot carries the fetch time
    assert usage.oauth_backoff_until() == 0  # cleared by the authoritative replace


# The shape the OAuth /usage endpoint returned for the private account on 2026-10-31
# (tp#1475) while it was in active use: ``five_hour: null`` and no ``session`` entry in
# ``limits[]`` — the account is metered by the week alone. Values are placeholders.
_OAUTH_USAGE_NO_SESSION: dict = {
    "five_hour": None,
    "seven_day": {"utilization": 4.0, "resets_at": "2026-07-11T14:59:59.649292+00:00"},
    "limits": [
        {
            "kind": "weekly_all",
            "group": "weekly",
            "percent": 4,
            "resets_at": "2026-07-11T14:59:59+00:00",
            "is_active": True,
        },
        _OAUTH_SCOPED_LIMIT,
    ],
}


def test_fetch_claude_usage_without_session_window_renders_explicit_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A /usage answer with ``five_hour: null`` caches no session window, and the card says
    so in words instead of a bare dash; ``ccc quota`` leaves the window out (tp#1475)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(usage, "_keychain_oauth_token", lambda _account: "tok")
    monkeypatch.setattr(
        usage, "_get_oauth_usage_body", lambda _token: (json.dumps(_OAUTH_USAGE_NO_SESSION), 0)
    )
    snap = usage.fetch_claude_usage("private", now=_NOW)
    assert snap is not None and snap.five_hour is None and snap.seven_day is not None
    data = json.loads(usage._usage_path("private").read_text(encoding="utf-8"))
    assert data["five_hour"] is None
    cached = usage.read_usage("private")
    assert cached is not None and cached.five_hour is None
    plain = usage.render_usage(cached, now=_NOW + 60).plain
    assert f"Session: {usage.CLAUDE_NO_SESSION_LABEL}" in plain
    assert "Session: —" not in plain
    assert "Week: Resets in " in plain and "4%" in plain


def test_render_usage_missing_session_row_fits_card() -> None:
    """The explicit no-session row fits the card's inner width (no wrap, no clip)."""
    assert cell_len(f"Session: {usage.CLAUDE_NO_SESSION_LABEL}") <= usage._CARD_INNER_WIDTH


def test_render_usage_missing_session_stale_keeps_dash() -> None:
    """A snapshot too old for the session window cannot vouch that none is open: dash."""
    snap = usage.Usage(
        captured_at=_NOW - usage._SESSION_STALE_AFTER_SEC - 1,
        five_hour=None,
        seven_day=usage.Window(4, _NOW + 3 * 86400),
    )
    plain = usage.render_usage(snap, now=_NOW).plain
    assert "Session: —" in plain
    assert usage.CLAUDE_NO_SESSION_LABEL not in plain


def test_render_usage_missing_session_full_week_drops_row() -> None:
    """A full week still drops the session row entirely, label or not."""
    snap = usage.Usage(
        captured_at=_NOW,
        five_hour=None,
        seven_day=usage.Window(100, _NOW + 3 * 86400),
    )
    plain = usage.render_usage(snap, now=_NOW).plain
    assert "Session:" not in plain
    assert "Week: Resets in " in plain


def test_render_work_usage_missing_session_uses_same_label() -> None:
    """Both Claude cards share the wording; the Codex card keeps its dash."""
    snap = usage.Usage(captured_at=_NOW, five_hour=None, seven_day=usage.Window(4, _NOW + 86400))
    assert f"Session: {usage.CLAUDE_NO_SESSION_LABEL}" in usage.render_work_usage(snap, _NOW).plain
    assert "Session: —" in usage.render_codex_usage(snap, now=_NOW).plain


def test_claude_usage_stale_false_during_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A future backoff suppresses staleness even when the last fetch is ancient."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "five_hour": {"used_percentage": 3, "resets_at": _NOW + 3600},
            "oauth_fetched_at": _NOW - 100000,  # ancient — normally very stale
            "oauth_backoff_until": _NOW + 3600,
        },
    )
    assert usage.claude_usage_stale("private", 600, now=_NOW) is False  # backoff wins
    # Once the backoff passes, the ancient fetch makes it stale again.
    assert usage.claude_usage_stale("private", 600, now=_NOW + 3601) is True


def test_write_usage_preserves_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A statusline merge write preserves a persisted oauth_backoff_until verbatim."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    reset_week = _NOW + 5 * 86400
    _seed_snapshot(
        "private",
        {
            "captured_at": _NOW,
            "five_hour": {"used_percentage": 10, "resets_at": _NOW + 3600},
            "seven_day": {"used_percentage": 20, "resets_at": reset_week},
            "oauth_backoff_until": _NOW + 3600,
        },
    )
    statusline = {
        "five_hour": {"used_percentage": 12, "resets_at": _NOW + 3600},
        "seven_day": {"used_percentage": 25, "resets_at": reset_week},
    }
    assert usage.write_usage(statusline, now=_NOW + 5) is True
    assert usage.oauth_backoff_until() == _NOW + 3600  # survived the merge


def test_adaptive_interval_picks_active_only_when_shorter_and_working() -> None:
    # Working + a shorter active interval → the active interval wins.
    assert usage.adaptive_interval(900, 300, active=True) == 300
    # Not working → always the idle interval, regardless of the active value.
    assert usage.adaptive_interval(900, 300, active=False) == 900
    # Guard rails: active can only ever make refreshes MORE frequent, never less.
    assert usage.adaptive_interval(900, 0, active=True) == 900  # 0 disables the speed-up
    assert usage.adaptive_interval(900, 900, active=True) == 900  # not shorter → ignored
    assert usage.adaptive_interval(900, 1200, active=True) == 900  # larger → ignored
    assert usage.adaptive_interval(900, -5, active=True) == 900  # negative → ignored
    # Floats (the render cadence) work the same way.
    assert usage.adaptive_interval(5.0, 2.0, active=True) == 2.0
    assert usage.adaptive_interval(5.0, 2.0, active=False) == 5.0


def _blocked_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, healthy: dict
) -> usage.Usage | None:
    """A refusal logged after a healthy reading, as the real sequence goes."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    usage._codex_cache.clear()
    _write_codex_rollout(tmp_path, healthy, name="healthy", mtime=1782300000)
    _write_codex_rollout(tmp_path, _CODEX_PREMIUM_DEPLETED, name="refused", mtime=1782301000)
    return usage.read_codex_usage(now=_NOW)


def test_refusal_pins_the_filled_window_to_100(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """81% pre-limit must be reported as 100%, or consumers see phantom headroom."""
    healthy = dict(
        _CODEX_RATE_LIMITS,
        primary={"used_percent": 81.0, "window_minutes": 300, "resets_at": 1782320400},
        secondary={"used_percent": 60.0, "window_minutes": 10080, "resets_at": 1782893849},
    )
    snap = _blocked_snapshot(tmp_path, monkeypatch, healthy)
    assert snap is not None and snap.blocked
    assert snap.blocked_reason == "included usage limit reached (no credit overflow)"
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 100.0
    assert snap.five_hour.resets_at == 1782320400  # reset preserved: when access returns
    assert snap.seven_day is not None and snap.seven_day.used_percentage == 60.0


def test_refusal_pins_the_most_consumed_window_not_always_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A weekly exhaustion must pin the WEEKLY window, not the barely-used session."""
    healthy = dict(
        _CODEX_RATE_LIMITS,
        primary={"used_percent": 30.0, "window_minutes": 300, "resets_at": 1782320400},
        secondary={"used_percent": 95.0, "window_minutes": 10080, "resets_at": 1782893849},
    )
    snap = _blocked_snapshot(tmp_path, monkeypatch, healthy)
    assert snap is not None
    assert snap.seven_day is not None and snap.seven_day.used_percentage == 100.0
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 30.0


def test_refusal_never_pins_a_window_whose_reset_already_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired window is not live, so it cannot be the one that is full."""
    healthy = dict(
        _CODEX_RATE_LIMITS,
        primary={"used_percent": 99.0, "window_minutes": 300, "resets_at": _NOW - 60},
        secondary={"used_percent": 40.0, "window_minutes": 10080, "resets_at": 1782893849},
    )
    snap = _blocked_snapshot(tmp_path, monkeypatch, healthy)
    assert snap is not None
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 99.0
    assert snap.seven_day is not None and snap.seven_day.used_percentage == 100.0


def test_quota_reports_codex_blocked_with_the_filled_window_and_its_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ccc quota -p codex`` must exit blocked and name when access returns."""
    from command_center import quota

    healthy = dict(
        _CODEX_RATE_LIMITS,
        primary={"used_percent": 81.0, "window_minutes": 300, "resets_at": 1782320400},
        secondary={"used_percent": 60.0, "window_minutes": 10080, "resets_at": 1782893849},
    )
    _blocked_snapshot(tmp_path, monkeypatch, healthy)
    usage._codex_cache.clear()
    # A seat with no auth.json is UNKNOWN (fail-open, "we could not measure it"), so the
    # fixture home carries one — the verdict under test is the refusal, not the login.
    (tmp_path / "auth.json").write_text("{}", encoding="utf-8")
    prov = quota._codex_seat_quota("codex", "default", tmp_path, _NOW, {})
    assert prov.state == quota.BLOCKED
    assert prov.blocked_by == "five_hour"
    assert prov.resets_at == 1782320400
    assert prov.windows["five_hour"].used_pct == 100.0
