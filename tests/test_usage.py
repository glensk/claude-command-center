"""Tests for the account-wide /usage snapshot capture, format, and render."""

from __future__ import annotations

import io
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from usagestub import (
    _CODEX_PREMIUM_NULL,
    _CODEX_RATE_LIMITS,
    _NOW,
    _write_codex_rollout,
)

from command_center import cli, config, usage

# A realistic status-line rate_limits payload (the live shape, verified).
_RATE_LIMITS = {
    "five_hour": {"used_percentage": 27, "resets_at": 1782320400},
    "seven_day": {"used_percentage": 93, "resets_at": 1782338400},
}


def test_format_reset_hours_and_minutes() -> None:
    # +1h 4m
    assert usage.format_reset(_NOW + 3600 + 4 * 60, now=_NOW) == "in 1h 4m"


def test_format_reset_days_hours_minutes() -> None:
    assert usage.format_reset(_NOW + 4 * 86400 + 13 * 3600 + 4 * 60, now=_NOW) == "in 4d 13h 4m"


def test_format_reset_minutes_only() -> None:
    assert usage.format_reset(_NOW + 9 * 60, now=_NOW) == "in 9m"


def test_format_reset_past_is_now() -> None:
    assert usage.format_reset(_NOW - 10, now=_NOW) == "now"


def test_codex_exhausted_window_matches_live_quota_preflight() -> None:
    snap = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(100.0, _NOW + 3600),
        seven_day=usage.Window(75.0, _NOW + 7 * 86400),
    )
    exhausted = usage.codex_exhausted_window(snap, now=_NOW)
    assert exhausted is not None
    assert exhausted[0] == "5h"
    assert exhausted[1].resets_at == _NOW + 3600

    # Stale exhausted windows do not block after their reset passed.
    stale = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(100.0, _NOW - 1),
        seven_day=usage.Window(99.9, _NOW + 7 * 86400),
    )
    assert usage.codex_exhausted_window(stale, now=_NOW) is None

    # If both live windows are exhausted, the most-consumed one wins, like codex-in-claude.
    both = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(100.0, _NOW + 3600),
        seven_day=usage.Window(101.0, _NOW + 7 * 86400),
    )
    chosen = usage.codex_exhausted_window(both, now=_NOW)
    assert chosen is not None and chosen[0] == "weekly"


def test_write_then_read_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert usage.write_usage(_RATE_LIMITS, now=_NOW) is True
    snap = usage.read_usage()
    assert snap is not None
    assert snap.captured_at == _NOW
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 27
    assert snap.five_hour.resets_at == 1782320400
    assert snap.seven_day is not None and snap.seven_day.used_percentage == 93


def test_write_skips_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    # First a good snapshot, then an empty payload must NOT clobber it.
    assert usage.write_usage(_RATE_LIMITS, now=_NOW) is True
    assert usage.write_usage({}, now=_NOW + 10) is False
    assert usage.write_usage(None, now=_NOW + 10) is False
    snap = usage.read_usage()
    assert snap is not None and snap.captured_at == _NOW  # unchanged


def test_write_drops_past_resets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    # Both windows already reset (idle session's stale snapshot): nothing live to
    # persist, so it must not write a past reset that would render as "Resets now".
    past = {
        "five_hour": {"used_percentage": 60, "resets_at": _NOW - 100},
        "seven_day": {"used_percentage": 20, "resets_at": _NOW - 200},
    }
    assert usage.write_usage(past, now=_NOW) is False
    assert usage.read_usage() is None


def test_write_stale_does_not_clobber_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    fresh = {
        "five_hour": {"used_percentage": 20, "resets_at": _NOW + 3 * 3600},
        "seven_day": {"used_percentage": 50, "resets_at": _NOW + 5 * 86400},
    }
    # A concurrent idle session reports an older (here already-past) snapshot.
    stale = {
        "five_hour": {"used_percentage": 99, "resets_at": _NOW - 86400},
        "seven_day": {"used_percentage": 99, "resets_at": _NOW - 2 * 86400},
    }
    assert usage.write_usage(fresh, now=_NOW) is True
    usage.write_usage(stale, now=_NOW + 5)  # must not pull the snapshot backward
    snap = usage.read_usage()
    assert snap is not None and snap.five_hour is not None and snap.seven_day is not None
    assert snap.five_hour.resets_at == _NOW + 3 * 3600
    assert snap.five_hour.used_percentage == 20  # fresh value preserved
    assert snap.seven_day.resets_at == _NOW + 5 * 86400


def test_write_same_reset_keeps_higher_pct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    reset = _NOW + 5 * 86400  # one fixed weekly boundary, shared by every session
    high = {
        "five_hour": {"used_percentage": 28, "resets_at": _NOW + 3600},
        "seven_day": {"used_percentage": 28, "resets_at": reset},
    }
    # An idle session reports a days-old, lower total for the SAME weekly window.
    stale_low = {
        "five_hour": {"used_percentage": 28, "resets_at": _NOW + 3600},
        "seven_day": {"used_percentage": 8, "resets_at": reset},
    }
    assert usage.write_usage(high, now=_NOW) is True
    usage.write_usage(stale_low, now=_NOW + 3)  # must not flip the card down (8% ↔ 28%)
    snap = usage.read_usage()
    assert snap is not None and snap.seven_day is not None
    assert snap.seven_day.used_percentage == 28
    # A genuinely higher cumulative total still lands.
    higher = {
        "five_hour": {"used_percentage": 28, "resets_at": _NOW + 3600},
        "seven_day": {"used_percentage": 31, "resets_at": reset},
    }
    usage.write_usage(higher, now=_NOW + 6)
    snap = usage.read_usage()
    assert snap is not None and snap.seven_day is not None
    assert snap.seven_day.used_percentage == 31


def test_write_adopts_later_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    first = {
        "five_hour": {"used_percentage": 80, "resets_at": _NOW + 600},
        "seven_day": {"used_percentage": 10, "resets_at": _NOW + 86400},
    }
    # The 5h window genuinely rolled: a later reset boundary is the new window.
    rolled = {
        "five_hour": {"used_percentage": 5, "resets_at": _NOW + 5 * 3600},
        "seven_day": {"used_percentage": 10, "resets_at": _NOW + 86400},
    }
    assert usage.write_usage(first, now=_NOW) is True
    assert usage.write_usage(rolled, now=_NOW + 10) is True
    snap = usage.read_usage()
    assert snap is not None and snap.five_hour is not None
    assert snap.five_hour.resets_at == _NOW + 5 * 3600  # later reset adopted
    assert snap.five_hour.used_percentage == 5


def test_read_missing_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert usage.read_usage() is None


# --- per-account usage snapshots (multi-account) --------------------------------


def _two_accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Pin two accounts (private + work) and return the work config dir."""
    work_dir = tmp_path / "claude-work"
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": config.claude_home(), "work": work_dir},
    )
    return work_dir


def test_per_account_write_read_roundtrip_and_no_cross_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each account keeps its own numbers; a work write never touches the private card."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _two_accounts(tmp_path, monkeypatch)
    private_rl = {
        "five_hour": {"used_percentage": 10, "resets_at": _NOW + 3600},
        "seven_day": {"used_percentage": 15, "resets_at": _NOW + 7 * 86400},
    }
    work_rl = {
        "five_hour": {"used_percentage": 80, "resets_at": _NOW + 3600},
        "seven_day": {"used_percentage": 90, "resets_at": _NOW + 7 * 86400},
    }
    assert usage.write_usage(private_rl, account="private", now=_NOW) is True
    assert usage.write_usage(work_rl, account="work", now=_NOW) is True

    # The default account still lives in usage.json; work lives in its own hashed file.
    assert (config.app_home() / "usage.json").exists()
    work_files = list(config.app_home().glob("usage-work-*.json"))
    assert len(work_files) == 1

    priv = usage.read_usage()  # default "private"
    work = usage.read_usage("work")
    assert priv is not None and priv.five_hour is not None
    assert work is not None and work.five_hour is not None
    # No cross-account _merge_window: the work snapshot cannot pull the private card.
    assert priv.five_hour.used_percentage == 10
    assert work.five_hour.used_percentage == 80


def test_work_write_never_lands_in_usage_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write routed to a non-default account must not create/populate usage.json."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _two_accounts(tmp_path, monkeypatch)
    assert usage.write_usage(_RATE_LIMITS, account="work", now=_NOW) is True
    assert not (config.app_home() / "usage.json").exists()
    assert usage.read_usage() is None  # the private card stays empty


def test_read_refuses_on_config_dir_hash_mismatch_default_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remapping an account's dir (usage.json's fixed name) refuses the stale payload."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    dir_a = tmp_path / "acct-a"
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"private": dir_a})
    assert usage.write_usage(_RATE_LIMITS, account="private", now=_NOW) is True
    assert usage.read_usage() is not None  # same dir → served

    # Reuse the label "private" for a DIFFERENT dir: the stored config_dir_hash no
    # longer matches, so the previous account's numbers must not be served.
    dir_b = tmp_path / "acct-b"
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"private": dir_b})
    assert usage.read_usage() is None


def test_read_refuses_on_label_reuse_for_nondefault_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write under work→dirA, remap work→dirB, read_usage('work') returns None."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    monkeypatch.setattr(
        config, "claude_config_dirs", lambda: {"private": config.claude_home(), "work": dir_a}
    )
    assert usage.write_usage(_RATE_LIMITS, account="work", now=_NOW) is True
    assert usage.read_usage("work") is not None
    monkeypatch.setattr(
        config, "claude_config_dirs", lambda: {"private": config.claude_home(), "work": dir_b}
    )
    assert usage.read_usage("work") is None


def test_legacy_hashless_usage_json_reads_for_default_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-existing usage.json (no config_dir_hash) is accepted for private only."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    app_home = config.app_home()
    app_home.mkdir(parents=True, exist_ok=True)
    legacy = {
        "captured_at": _NOW,
        "five_hour": {"used_percentage": 12, "resets_at": _NOW + 3600},
        "seven_day": {"used_percentage": 34, "resets_at": _NOW + 7 * 86400},
    }
    (app_home / "usage.json").write_text(json.dumps(legacy), encoding="utf-8")
    snap = usage.read_usage()  # default private → accepted
    assert snap is not None and snap.five_hour is not None
    assert snap.five_hour.used_percentage == 12

    # The same hashless payload placed at a non-default account's path is refused.
    monkeypatch.setattr(
        config, "claude_config_dirs", lambda: {"private": config.claude_home(), "work": tmp_path}
    )
    work_path = usage._usage_path("work")
    work_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert usage.read_usage("work") is None


def test_concurrent_writers_no_corruption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Many concurrent writers leave valid JSON, the highest total, and no stray temp."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))

    def worker(pct: int) -> None:
        rl = {
            "five_hour": {"used_percentage": pct, "resets_at": _NOW + 3600},
            "seven_day": {"used_percentage": pct, "resets_at": _NOW + 7 * 86400},
        }
        for _ in range(25):
            usage.write_usage(rl, now=_NOW)

    threads = [threading.Thread(target=worker, args=(pct,)) for pct in (10, 20, 30, 40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    snap = usage.read_usage()  # valid JSON survived the concurrent writers
    assert snap is not None and snap.five_hour is not None
    # Same reset → higher cumulative percentage wins the merge, monotonically; the
    # highest writer (40) sticks once written, proving the merge stayed consistent.
    assert snap.five_hour.used_percentage == 40
    # No stray temp files left behind (mkstemp + os.replace, never a fixed .tmp name).
    assert list(config.app_home().glob("*.tmp")) == []


def test_atomic_write_cleans_temp_on_non_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-OSError mid-write leaves no stray temp (the old `except OSError` leaked)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    config.app_home().mkdir(parents=True, exist_ok=True)
    target = config.app_home() / "usage.json"
    with pytest.raises(TypeError):
        usage._atomic_write_json(target, {"x": object()})
    assert list(config.app_home().glob("*.tmp")) == []


def test_atomic_write_cleans_temp_on_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KeyboardInterrupt at the replace leaves no temp AND does not touch the target."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    config.app_home().mkdir(parents=True, exist_ok=True)
    target = config.app_home() / "usage.json"
    target.write_text('{"kept": true}', encoding="utf-8")

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(usage.os, "replace", _boom)
    with pytest.raises(KeyboardInterrupt):
        usage._atomic_write_json(target, {"kept": False})
    assert list(config.app_home().glob("*.tmp")) == []
    assert target.read_text(encoding="utf-8") == '{"kept": true}'


def test_sweep_removes_only_stale_temps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Orphans older than the threshold go; a fresh temp, the cache and the lock stay."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    home = config.app_home()
    home.mkdir(parents=True, exist_ok=True)
    stale = home / "usage.json.aaaaaaaa.tmp"
    fresh = home / "usage.json.bbbbbbbb.tmp"
    for path in (stale, fresh):
        path.write_text("{}", encoding="utf-8")
    old = time.time() - 7200
    os.utime(stale, (old, old))
    cache = home / "usage.json"
    cache.write_text("{}", encoding="utf-8")
    lock = home / "usage.json.lock"
    lock.write_text("", encoding="utf-8")

    assert usage.sweep_stale_temps() == 1
    assert not stale.exists()
    assert fresh.exists() and cache.exists() and lock.exists()


def test_sweep_covers_every_producer_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-account `usage-<hash>.json`, `copilot_usage.json` and per-home Codex orphans too."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    home = config.app_home()
    home.mkdir(parents=True, exist_ok=True)
    old = time.time() - 7200
    for name in (
        "usage-work-b6f4d184.json.cccccccc.tmp",
        "copilot_usage.json.dddddddd.tmp",
        "codex_usage-a1b2c3d4.json.eeeeeeee.tmp",
        "codex-rollout-evidence-v1.json.ffffffff.tmp",
    ):
        path = home / name
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (old, old))

    assert usage.sweep_stale_temps() == 4
    assert list(home.glob("*.tmp")) == []


def test_sweep_ignores_foreign_temps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Other subsystems' temps are never in the deletion set, however old they are."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    home = config.app_home()
    home.mkdir(parents=True, exist_ok=True)
    old = time.time() - 7200
    foreign = ["config.toml.eeeeeeee.tmp", "future_sync_state.json.tmp", "resume_queue.tmp"]
    for name in foreign:
        path = home / name
        path.write_text("", encoding="utf-8")
        os.utime(path, (old, old))

    assert usage.sweep_stale_temps() == 0
    assert sorted(p.name for p in home.glob("*.tmp")) == sorted(foreign)


def test_sweep_survives_unlink_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A temp that vanishes (or cannot be removed) mid-sweep is skipped, not raised."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    home = config.app_home()
    home.mkdir(parents=True, exist_ok=True)
    old = time.time() - 7200
    for name in ("usage.json.ffffffff.tmp", "usage.json.gggggggg.tmp"):
        path = home / name
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (old, old))

    real_unlink = Path.unlink
    calls = {"n": 0}

    def _flaky(self: Path, *, missing_ok: bool = False) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("boom")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _flaky)
    assert usage.sweep_stale_temps() == 1


def test_render_contains_labels_pct_and_relative_reset() -> None:
    snap = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(27, 1782320400),
        seven_day=usage.Window(93, 1782338400),
    )
    plain = usage.render_usage(snap, now=_NOW).plain
    # The standalone title lines are gone; the window name is embossed on the bar.
    assert "Session: Resets in " in plain
    assert "Week: Resets in " in plain
    assert "Current session" not in plain and "Current week" not in plain
    assert "27%" in plain and "93%" in plain
    # Reset is relative, not an absolute clock time.
    assert "(Europe" not in plain and "am" not in plain
    # The percentage is right-aligned to the card's inner width (no dead space).
    for line in plain.splitlines():
        assert len(line) == usage._CARD_INNER_WIDTH


def test_render_empty_placeholder() -> None:
    plain = usage.render_usage(None, now=_NOW).plain
    assert "start a turn" in plain


def test_render_usage_accent_distinguishes_private_and_work() -> None:
    """The two Claude cards read apart: private gold vs work blue reset-label accent."""
    snap = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(27, 1782320400),
        seven_day=usage.Window(93, 1782338400),
    )

    def accent_styles(text: object) -> set[str]:
        return {str(span.style) for span in text.spans}  # type: ignore[attr-defined]

    private = usage.render_usage(snap, now=_NOW)  # default gold accent
    work = usage.render_usage(snap, now=_NOW, accent=usage._CLAUDE_WORK_ACCENT)
    # The gold accent appears in the private card and not the work card (and vice versa),
    # while the per-bar usage fills (27% session → green, 93% week → red) are in both.
    assert any(usage._CLAUDE_ACCENT in s for s in accent_styles(private))
    assert not any(usage._CLAUDE_ACCENT in s for s in accent_styles(work))
    assert any(usage._CLAUDE_WORK_ACCENT in s for s in accent_styles(work))
    assert any(usage._FILL_GREEN in s for s in accent_styles(private))
    assert any(usage._FILL_RED in s for s in accent_styles(private))
    assert any(usage._FILL_GREEN in s for s in accent_styles(work))
    assert any(usage._FILL_RED in s for s in accent_styles(work))
    # The render_work_usage convenience wrapper is exactly render_usage with the work accent.
    assert usage.render_work_usage(snap, now=_NOW).plain == work.plain
    assert accent_styles(usage.render_work_usage(snap, now=_NOW)) == accent_styles(work)


def test_render_usage_session_stale_shows_bare_pct_no_bar() -> None:
    """A snapshot older than the session window's own lifetime (5h) drops the bar for
    a bare '?%' — a colour would otherwise imply a live reading it can't support."""
    snap = usage.Usage(
        captured_at=_NOW - usage._SESSION_STALE_AFTER_SEC - 1,  # just past 5h
        five_hour=usage.Window(27, _NOW + 3600),
        seven_day=usage.Window(93, _NOW + 7 * 86400),
    )
    plain = usage.render_usage(snap, now=_NOW).plain
    assert "Session: ?%" in plain
    assert "27%" not in plain  # the stale bar's own percentage is gone, not just hidden
    # The week window is only 5h+1s old too — well under its own 7d threshold — so it
    # still renders as a live bar.
    assert "Week: Resets in " in plain
    assert "93%" in plain


def test_render_usage_week_stale_shows_bare_pct_no_bar() -> None:
    """Past 7d old, the week row goes stale too — independently of the session row."""
    snap = usage.Usage(
        captured_at=_NOW - usage._WEEK_STALE_AFTER_SEC - 1,  # just past 7d
        five_hour=usage.Window(27, _NOW + 3600),
        seven_day=usage.Window(93, _NOW + 7 * 86400),
    )
    plain = usage.render_usage(snap, now=_NOW).plain
    # 7d-old is also >5h old, so both rows go stale off the one shared captured_at clock.
    assert "Session: ?%" in plain
    assert "Week: ?%" in plain
    assert "27%" not in plain and "93%" not in plain


def test_render_usage_fresh_snapshot_keeps_bars() -> None:
    """Just under both thresholds, the bars render exactly as before (regression guard)."""
    snap = usage.Usage(
        captured_at=_NOW - usage._SESSION_STALE_AFTER_SEC + 1,
        five_hour=usage.Window(27, _NOW + 3600),
        seven_day=usage.Window(93, _NOW + 7 * 86400),
    )
    plain = usage.render_usage(snap, now=_NOW).plain
    assert "Session: Resets in " in plain and "27%" in plain
    assert "Week: Resets in " in plain and "93%" in plain
    assert "?%" not in plain


def test_render_codex_usage_never_goes_stale() -> None:
    """The Codex card shares `_render_card` but opts out of staleness (`staleness=None`
    by default) — its own source is already 'as fresh as the last token_count event'."""
    snap = usage.Usage(
        captured_at=_NOW - usage._WEEK_STALE_AFTER_SEC - 100,  # ancient by Claude's rule
        five_hour=usage.Window(27, _NOW + 3600),
        seven_day=usage.Window(93, _NOW + 7 * 86400),
    )
    plain = usage.render_codex_usage(snap, now=_NOW).plain
    assert "?%" not in plain
    assert "27%" in plain and "93%" in plain


def test_fill_for_pct_thresholds() -> None:
    """green ≤65, orange 66–85, red ≥86 — inclusive at each upper boundary."""
    assert usage._fill_for_pct(0) == usage._FILL_GREEN
    assert usage._fill_for_pct(65) == usage._FILL_GREEN
    assert usage._fill_for_pct(66) == usage._FILL_ORANGE
    assert usage._fill_for_pct(85) == usage._FILL_ORANGE
    assert usage._fill_for_pct(86) == usage._FILL_RED
    assert usage._fill_for_pct(100) == usage._FILL_RED


def test_claude_card_high_usage_is_red_while_codex_keeps_its_fill() -> None:
    """A high-usage Claude bar turns red; the Codex card keeps its flat brand fill."""
    snap = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(95, 1782320400),
        seven_day=usage.Window(97, 1782338400),
    )

    def fills(text: object) -> set[str]:
        return {str(span.style) for span in text.spans}  # type: ignore[attr-defined]

    claude = usage.render_usage(snap, now=_NOW)
    codex = usage.render_codex_usage(snap, now=_NOW)
    # Both Claude bars are ≥86% → red, and never fall back to the flat periwinkle fill.
    assert any(usage._FILL_RED in s for s in fills(claude))
    assert not any(usage._FILL_COLOR in s for s in fills(claude))
    # The Codex card is unchanged: flat _CODEX_FILL, no threshold colours.
    assert any(usage._CODEX_FILL in s for s in fills(codex))
    assert not any(usage._FILL_RED in s for s in fills(codex))


def test_statusline_capture_usage_reads_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    # The capture path uses wall-clock now, so the resets must be in the real
    # future — a window whose reset is already past is dropped as stale.
    live = {
        "five_hour": {"used_percentage": 27, "resets_at": int(time.time()) + 3600},
        "seven_day": {"used_percentage": 93, "resets_at": int(time.time()) + 7 * 86400},
    }
    payload = json.dumps({"session_id": "s1", "rate_limits": live})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    # No session row needed: --capture-usage runs before the store lookup.
    args = SimpleNamespace(session="s1", capture_usage=True)
    rc = cli.cmd_statusline(args)  # type: ignore[arg-type]
    assert rc == 0
    snap = usage.read_usage()
    assert snap is not None and snap.seven_day is not None
    assert snap.seven_day.used_percentage == 93


def test_read_codex_usage_maps_windows_by_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    usage._codex_cache.clear()  # reset the module-level parse cache
    _write_codex_rollout(tmp_path, _CODEX_RATE_LIMITS, name="a")
    snap = usage.read_codex_usage(now=_NOW)
    assert snap is not None
    # The 300-minute window feeds Session; the 10080-minute window feeds Week.
    assert snap.five_hour is not None and snap.five_hour.used_percentage == 12.0
    assert snap.five_hour.resets_at == 1782320400
    assert snap.seven_day is not None and snap.seven_day.used_percentage == 45.0
    assert snap.seven_day.resets_at == 1782893849


def test_read_codex_usage_primary_weekly_window_does_not_fill_five_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    usage._codex_cache.clear()
    weekly_only = {
        "limit_id": "codex",
        "primary": {
            "used_percent": 45.0,
            "window_minutes": 10080,
            "resets_at": 1782893849,
        },
        "secondary": None,
        "plan_type": "team",
    }
    _write_codex_rollout(tmp_path, weekly_only, name="weekly-primary")
    snap = usage.read_codex_usage(now=_NOW)
    assert snap is not None
    assert snap.five_hour is None
    assert snap.seven_day == usage.Window(used_percentage=45.0, resets_at=1782893849)
    plain = usage.render_codex_usage(snap, now=_NOW).plain
    assert "Session: —" in plain
    assert "Week: Resets in " in plain and "45%" in plain


def test_read_codex_usage_none_when_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    usage._codex_cache.clear()
    # No sessions dir at all, then a rollout with no rate_limits → still None.
    assert usage.read_codex_usage(now=_NOW) is None
    usage._codex_cache.clear()
    _write_codex_rollout(tmp_path, None, name="empty")
    assert usage.read_codex_usage(now=_NOW) is None


def test_read_codex_usage_prefers_newest_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    usage._codex_cache.clear()
    old = dict(
        _CODEX_RATE_LIMITS,
        primary={"used_percent": 3.0, "window_minutes": 300, "resets_at": 1782320400},
    )
    new = dict(
        _CODEX_RATE_LIMITS,
        primary={"used_percent": 88.0, "window_minutes": 300, "resets_at": 1782320400},
    )
    _write_codex_rollout(tmp_path, old, name="old", mtime=1782300000)
    _write_codex_rollout(tmp_path, new, name="new", mtime=1782301000)
    snap = usage.read_codex_usage(now=_NOW)
    assert snap is not None and snap.five_hour is not None
    assert snap.five_hour.used_percentage == 88.0  # newest rollout wins


def test_read_codex_usage_skips_windowless_newest_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The newest file is a windowless ``premium`` block (the short-exec shape); an older
    # file carries the real windows. The reader must skip the former and find the latter,
    # else the card stays stuck on "(run Codex to populate)".
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    usage._codex_cache.clear()
    _write_codex_rollout(tmp_path, _CODEX_RATE_LIMITS, name="real", mtime=1782300000)
    _write_codex_rollout(tmp_path, _CODEX_PREMIUM_NULL, name="premium", mtime=1782301000)
    snap = usage.read_codex_usage(now=_NOW)
    assert snap is not None and snap.five_hour is not None
    assert snap.five_hour.used_percentage == 12.0  # the populated (older) block wins
    assert snap.seven_day is not None and snap.seven_day.used_percentage == 45.0


def test_read_codex_usage_skips_trailing_windowless_block_in_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A single rollout where a windowless ``premium`` block is logged AFTER the populated
    # ``codex`` block — the exact real-world shape. The shared duration-keyed event parser
    # scans from the end, so it must skip the trailing null block and return the populated one.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    usage._codex_cache.clear()
    day = tmp_path / "sessions" / "2026" / "06" / "24"
    day.mkdir(parents=True, exist_ok=True)
    path = day / "rollout-2026-06-24T10-00-00-mixed.jsonl"

    def _event(rate_limits: dict) -> str:
        return json.dumps(
            {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": rate_limits}}
        )

    path.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {}}),
                _event(_CODEX_RATE_LIMITS),  # populated, earlier
                _event(_CODEX_PREMIUM_NULL),  # windowless, trailing (newest in file)
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    snap = usage.read_codex_usage(now=_NOW)
    assert snap is not None and snap.five_hour is not None
    assert snap.five_hour.used_percentage == 12.0


def test_render_codex_usage_labels_and_color() -> None:
    snap = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(12, 1782320400),
        seven_day=usage.Window(45, 1782338400),
    )
    plain = usage.render_codex_usage(snap, now=_NOW).plain
    assert "Session: Resets in " in plain
    assert "Week: Resets in " in plain
    assert "Current session" not in plain and "Current week" not in plain
    assert "12%" in plain and "45%" in plain
    for line in plain.splitlines():
        assert len(line) == usage._CARD_INNER_WIDTH


def test_render_codex_usage_empty_placeholder() -> None:
    plain = usage.render_codex_usage(None, now=_NOW).plain
    assert "run Codex" in plain


def test_render_codex_usage_idle_window_reads_idle_not_a_drifting_reset() -> None:
    """tp#226: at 0% the endpoint reports ``reset_at = fetch time + window length`` (no
    window is open), which embossed as ``Resets in 4h 58m`` creeping forward on every
    refresh. Such a row reads ``idle`` — and the verdict keys on the snapshot's own
    capture time, so it does not flip as the render clock advances."""
    snap = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(0.0, _NOW + usage._WHAM_FIVE_HOUR_SEC + 2),  # 18002 s seen
        seven_day=usage.Window(0.0, _NOW + usage._WHAM_SEVEN_DAY_SEC),
    )
    for now in (_NOW, _NOW + 3600, _NOW + 4 * 3600):
        plain = usage.render_codex_usage(snap, now=now).plain
        assert "Session: free now" in plain
        assert "Week: free · opens on first use" in plain
        assert "Resets" not in plain
        for line in plain.splitlines():
            assert line.endswith("0%") and len(line) == usage._CARD_INNER_WIDTH
    # The two rows are judged independently: a used week keeps its real reset.
    mixed = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(0.0, _NOW + usage._WHAM_FIVE_HOUR_SEC),
        seven_day=usage.Window(16.0, _NOW + 447156),
    )
    plain = usage.render_codex_usage(mixed, now=_NOW).plain
    assert "Session: free now" in plain
    assert "Week: Resets in 5d 4h 12m" in plain and "16%" in plain


def test_full_week_drops_the_session_row_and_turns_red() -> None:
    """A week at 100% leaves nothing to spend, so the card shows only the red week bar;
    once a reading shows allowance again both rows come back."""
    full = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(0.0, _NOW + usage._WHAM_FIVE_HOUR_SEC),
        seven_day=usage.Window(100.0, _NOW + 166560),
    )
    card = usage.render_codex_usage(full, now=_NOW)
    assert card.plain.splitlines() == [line for line in card.plain.splitlines() if "Week" in line]
    assert "Session" not in card.plain and "100%" in card.plain
    assert any(usage._FILL_RED in str(span.style) for span in card.spans)
    open_again = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(0.0, _NOW + usage._WHAM_FIVE_HOUR_SEC),
        seven_day=usage.Window(3.0, _NOW + 600000),
    )
    card = usage.render_codex_usage(open_again, now=_NOW)
    assert "Session: " in card.plain and "Week: " in card.plain
    assert not any(usage._FILL_RED in str(span.style) for span in card.spans)


def test_render_codex_usage_idle_needs_both_zero_and_a_full_window() -> None:
    """A 0% row whose reset is nearer than a full window IS an open window (a window
    that just rolled over): it keeps ``Resets in …``. So does any used window whose
    reset happens to sit a full window away, and the Claude card keeps its reset label
    on every row — the idle rule is the Codex card's alone."""
    rolled = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(0.0, _NOW + usage._WHAM_FIVE_HOUR_SEC - 600),
        seven_day=usage.Window(0.0, _NOW + usage._WHAM_SEVEN_DAY_SEC - 600),
    )
    plain = usage.render_codex_usage(rolled, now=_NOW).plain
    assert "Session: Resets in 4h 50m" in plain
    assert "Week: Resets in 6d 23h 50m" in plain
    assert "free" not in plain
    # Inside the slack the window still counts as unopened.
    edge = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(0.0, _NOW + usage._WHAM_FIVE_HOUR_SEC - 60),
        seven_day=usage.Window(1.0, _NOW + usage._WHAM_SEVEN_DAY_SEC),
    )
    plain = usage.render_codex_usage(edge, now=_NOW).plain
    assert "Session: free now" in plain
    assert "Week: Resets in 7d 0h 0m" in plain and "1%" in plain
    # Claude cards: same shape, unchanged rendering.
    claude = usage.Usage(
        captured_at=_NOW,
        five_hour=usage.Window(0.0, _NOW + usage._WHAM_FIVE_HOUR_SEC),
        seven_day=usage.Window(0.0, _NOW + usage._WHAM_SEVEN_DAY_SEC),
    )
    plain = usage.render_usage(claude, now=_NOW).plain
    assert "Session: Resets in 5h 0m" in plain
    assert "Week: Resets in 7d 0h 0m" in plain
    assert "free" not in plain
