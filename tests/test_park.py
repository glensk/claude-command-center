"""Parked prompts (park.py + fire_at plumbing): scheduling, claims, dispatch, markers."""

from __future__ import annotations

import argparse
import io
import time
from pathlib import Path
from typing import Any

import pytest
from bridgestub import SID, TAB, World, fixture_screen, turn_end, user
from parkjobstub import LEDGER, NOW, _attach_setup, _box_draft, _grab_setup, _input_rows, _snapshot

from command_center import cli, config, daemon, park, usage
from command_center.bridge_target import guarded_paste
from command_center.snapshot import PsTimedOut
from command_center.store import Store

# ---- fire_time --------------------------------------------------------------


def test_fire_time_is_resets_at_plus_buffer_regardless_of_utilization() -> None:
    snap = _snapshot(five_hour=usage.Window(used_percentage=12.0, resets_at=NOW + 3600))
    assert park.fire_time(snap, "five_hour", NOW, 90) == NOW + 3690


def test_fire_time_none_without_usable_reset() -> None:
    assert park.fire_time(None, "five_hour", NOW) is None  # no snapshot
    snap = _snapshot(five_hour=usage.Window(used_percentage=100.0, resets_at=NOW - 10))
    assert park.fire_time(snap, "five_hour", NOW) is None  # reset already passed
    assert park.fire_time(snap, "seven_day", NOW) is None  # window absent
    assert park.fire_time(snap, "bogus", NOW) is None  # unknown window name


def test_fire_time_selects_only_the_requested_window() -> None:
    snap = _snapshot(
        five_hour=usage.Window(used_percentage=100.0, resets_at=NOW + 1000),
        seven_day=usage.Window(used_percentage=100.0, resets_at=NOW + 90_000),
    )
    assert park.fire_time(snap, "seven_day", NOW, 0) == NOW + 90_000


# ---- postpone_until ----------------------------------------------------------


def test_postpone_only_on_fresh_exhaustion_of_the_own_window() -> None:
    snap = _snapshot(seven_day=usage.Window(used_percentage=100.0, resets_at=NOW + 5000))
    assert park.postpone_until(snap, "seven_day", NOW, buffer_sec=90) == NOW + 5090


def test_postpone_ignores_other_windows() -> None:
    # An exhausted weekly window must never hold back a five_hour job (debate R2-O1).
    snap = _snapshot(
        five_hour=usage.Window(used_percentage=40.0, resets_at=NOW + 900),
        seven_day=usage.Window(used_percentage=100.0, resets_at=NOW + 500_000),
    )
    assert park.postpone_until(snap, "five_hour", NOW) is None


def test_retired_fable_week_window_reads_as_seven_day() -> None:
    """A job armed on the retired ``fable_week`` window fires and postpones on ``seven_day``."""
    assert park.normalize_window("fable_week") == "seven_day"
    assert park.normalize_window("five_hour") == "five_hour"
    assert "fable_week" not in park.WINDOW_CHOICES
    snap = _snapshot(seven_day=usage.Window(used_percentage=100.0, resets_at=NOW + 5000))
    assert park.fire_time(snap, "fable_week", NOW, 90) == NOW + 5090
    assert park.postpone_until(snap, "fable_week", NOW, buffer_sec=90) == NOW + 5090


def test_postpone_requires_fresh_oauth_and_real_exhaustion() -> None:
    stale = _snapshot(
        seven_day=usage.Window(used_percentage=100.0, resets_at=NOW + 5000),
        oauth_fetched_at=NOW - 3600,
    )
    assert park.postpone_until(stale, "seven_day", NOW) is None  # stale ⇒ fire as recorded
    fresh_ok = _snapshot(seven_day=usage.Window(used_percentage=99.0, resets_at=NOW + 5000))
    assert park.postpone_until(fresh_ok, "seven_day", NOW) is None  # not exhausted
    assert park.postpone_until(fresh_ok, "", NOW) is None  # no window recorded
    assert park.postpone_until(None, "seven_day", NOW) is None


# ---- format_fire ---------------------------------------------------------------


def test_format_fire_future_now_and_overdue() -> None:
    hhmm = time.strftime("%H:%M", time.localtime(NOW + 2220))
    assert park.format_fire(NOW + 2220, NOW) == f"fires {hhmm} (in 37m)"
    assert park.format_fire(NOW + 30, NOW) == "fires now"
    assert park.format_fire(NOW - park.FIRE_GRACE_SEC, NOW) == "fires now"
    assert park.format_fire(NOW - 300, NOW) == "overdue 5m"
    assert park.format_fire(NOW - (2 * 86400 + 3 * 3600), NOW) == "overdue 2d 3h"


# ---- prompt guards --------------------------------------------------------------


def test_prompt_size_error_caps_argv_budget() -> None:
    assert park.prompt_size_error("fine") is None
    assert "argv budget" in (park.prompt_size_error("x" * (park.MAX_PROMPT_BYTES + 1)) or "")


def test_resolve_prompt_positional_wins_and_empty_stdin_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = argparse.Namespace(prompt="do the thing", clipboard=False)
    assert park._resolve_prompt(args, "hdr") == (
        "do the thing",
        None,
    )
    empty = io.StringIO("")
    monkeypatch.setattr("sys.stdin", empty)
    text, err = park._resolve_prompt(argparse.Namespace(prompt=None, clipboard=False), "hdr")
    assert text is None and err is not None


def test_pick_editor_falls_back_when_configured_binary_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    monkeypatch.setenv("EDITOR", "code -w")  # the observed real-world failure
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/vim" if name == "vim" else None)
    argv, note = park._pick_editor()
    assert argv == ["vim"]
    assert note is not None and "code -w" in note
    # Nothing runnable at all → a final error, not a crash.
    monkeypatch.setattr(shutil, "which", lambda name: None)
    argv, note = park._pick_editor()
    assert argv is None and note is not None and note.startswith("error:")


def test_pick_editor_uses_configured_editor_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    monkeypatch.setenv("EDITOR", "code -w")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/local/bin/code")
    argv, note = park._pick_editor()
    assert argv == ["code", "-w"] and note is None


def test_grab_registers_armed_job_for_frontmost_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    notified = _grab_setup(monkeypatch, "panel prompt\nsecond line")
    assert cli.main(["park", "-g"]) == 0
    with Store() as store:
        job = next(s for s in store.list_sessions() if s.draft)
        assert job.cwd == "/tmp" and job.prompt == "panel prompt\nsecond line"
        assert job.fire_at == NOW + 1200 + park.DEFAULT_BUFFER_SEC
        assert job.fire_window == "five_hour" and job.aim == "panel prompt"
    assert notified == ["⏳ prompt parked"]


def test_grab_trusts_the_parked_folder_at_creation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#1512: a park is a human registration, so its folder is trusted right away."""
    from command_center import accounts, peek

    _grab_setup(monkeypatch, "panel prompt")
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(peek, "frontmost_iterm_cwd", lambda: str(repo))
    assert cli.main(["park", "-g"]) == 0
    with Store() as store:
        job = next(s for s in store.list_sessions() if s.draft)
    assert accounts.is_trusted(job.config_dir, repo)
    assert f"✅ trusted {repo.resolve()} for " in capsys.readouterr().err


def test_grab_cancel_registers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _grab_setup(monkeypatch, None)
    assert cli.main(["park", "-g"]) == 130
    with Store() as store:
        assert not [s for s in store.list_sessions() if s.draft]


def test_grab_attaches_to_live_session(monkeypatch: pytest.MonkeyPatch) -> None:
    notified = _attach_setup(monkeypatch, "the real prompt")
    assert cli.main(["park", "-g"]) == 0
    with Store() as store:
        row = store.get("live-1")
        assert row is not None and not row.draft
        assert row.prompt == "the real prompt"
        assert row.fire_at == NOW + 1200 + park.DEFAULT_BUFFER_SEC
        assert row.fire_window == "five_hour"
        assert not [s for s in store.list_sessions() if s.draft]  # NO detached job
    assert notified == ["⏳ prompt parked"]


def test_grab_new_job_flag_skips_attach(monkeypatch: pytest.MonkeyPatch) -> None:
    _attach_setup(monkeypatch, "detached prompt")
    assert cli.main(["park", "-g", "-j"]) == 0
    with Store() as store:
        row = store.get("live-1")
        assert row is not None and row.fire_at == 0 and row.prompt is None
        job = next(s for s in store.list_sessions() if s.draft)
        assert job.prompt == "detached prompt"


# ---- `ccc park -g -N` into the attached live tab: the paste guard (tp#1867 B4) -------

NOW_PROMPT = "tp1867 park now prompt"


@pytest.fixture(name="pnow")
def pnow_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The frontmost tab is an established live session (bridgestub World, whose store is
    the default one ``grab`` opens); the panel returns :data:`NOW_PROMPT`; the resolver's
    adapter and the paste deps each count their registry reads."""
    import dataclasses

    from command_center import bridge_target, peek
    from command_center.adapters import claude as claude_adapter

    _grab_setup(monkeypatch, NOW_PROMPT)
    world = World(tmp_path)
    world.write(user("earlier"), *turn_end())
    world.db = config.db_path()
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        store.update_fields(SID, iterm_session_id=TAB, config_dir=str(world.config_dir))
    monkeypatch.setattr(peek, "frontmost_iterm_uuid", lambda: TAB.rsplit(":", maxsplit=1)[-1])
    monkeypatch.setattr(peek, "_session_for_uuid", lambda store, uuid: store.get(SID))
    reads = {"adapter": 0, "deps": 0}

    class _CountingAdapter:
        def discover(self) -> list[Any]:
            reads["adapter"] += 1
            return [world.live()]

    def _deps_discover() -> list[Any]:
        reads["deps"] += 1
        return world.discover()

    monkeypatch.setattr(claude_adapter, "ClaudeAdapter", _CountingAdapter)
    deps = dataclasses.replace(world.deps(), discover=_deps_discover)
    monkeypatch.setattr(bridge_target, "default_deps", lambda: deps)
    notes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "command_center.notify.notify", lambda title, msg, channels: notes.append((title, msg))
    )
    return {"world": world, "reads": reads, "notes": notes, "deps": deps}


def _pnow_row() -> Any:
    with Store() as store:
        row = store.get(SID)
    assert row is not None
    return row


def test_paste_guard_park_now_empty_box_types_and_exits_0(
    pnow: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    world: World = pnow["world"]
    assert cli.main(["park", "-g", "-N"]) == 0
    assert world.texts == [NOW_PROMPT]
    row = _pnow_row()
    assert row.fire_at == 0 and row.prompt is None  # delivered, nothing armed
    assert pnow["notes"] == [("⏳ prompt delivered", f"delivered into session {SID[:8]}")]
    assert f"delivered into session {SID[:8]}" in capsys.readouterr().out


def test_park_now_ledger_row_is_user_park_now_without_text(
    pnow: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """P3 (tp#2170): the panel-typed prompt gets one ``park_now`` / ``user`` row."""
    from command_center.input_ledger import content_sha

    world: World = pnow["world"]
    assert cli.main(["park", "-g", "-N"]) == 0
    (row,) = _input_rows()
    assert (row["kind"], row["origin"], row["state"]) == ("park_now", "user", "pending")
    assert row["session_id"] == SID and row["content_sha"] == content_sha(NOW_PROMPT)
    assert row["transcript_path"] == str(world.transcript)
    out = capsys.readouterr()
    for blob in [*map(str, row.values()), out.out, out.err]:
        assert NOW_PROMPT not in blob


def test_park_now_held_paste_writes_no_row_and_the_daemon_paste_does(
    pnow: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3 held → no row; P4 (the daemon's default attached paster) → one
    ``attached_paste`` / ``caller`` row (tp#2170)."""
    from command_center.input_ledger import content_sha

    world: World = pnow["world"]
    world.screen = fixture_screen("draft_one_line")
    assert cli.main(["park", "-g", "-N"]) == 0
    assert not _input_rows()
    world.screen = fixture_screen("empty_idle")
    monkeypatch.setattr(daemon, "notify", lambda title, msg, channels: None)
    monkeypatch.setattr(usage, "read_usage", lambda label: None)
    monkeypatch.setattr(time, "time", lambda: NOW + 600)
    with Store() as store:
        daemon._deliver_attached_prompts(
            store,
            config.load_config(),
            daemon.DaemonReport(),
            False,
            {SID: world.live()},
            still_alive=lambda sid: True,
        )
    assert world.texts == [NOW_PROMPT]
    (row,) = _input_rows()
    assert (row["kind"], row["origin"], row["state"]) == ("attached_paste", "caller", "pending")
    assert row["content_sha"] == content_sha(NOW_PROMPT)
    assert NOW_PROMPT not in repr(row)


def test_paste_guard_park_now_draft_parks_with_the_hold_lease(
    pnow: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    world: World = pnow["world"]
    world.screen = fixture_screen("draft_one_line")
    assert cli.main(["park", "-g", "-N"]) == 0
    assert not world.texts
    row = _pnow_row()
    lease = daemon.hold_lease(config.load_config(), NOW)
    assert lease == NOW + 240
    assert (row.prompt, row.fire_at, row.fire_window) == (NOW_PROMPT, lease, "")
    assert (row.prompt_held_since, row.prompt_held_notice_at) == (NOW, NOW)
    retry = time.strftime("%H:%M", time.localtime(lease))
    want = (
        f"the input box of {SID[:8]} holds 28 chars — clear it in that tab — prompt parked, "
        f"retrying at {retry}"
    )
    assert pnow["notes"] == [("⏳ prompt held", want)]
    out = capsys.readouterr().out
    assert want in out
    for text in (want, out):
        assert NOW_PROMPT not in text and _box_draft() not in text


def test_paste_guard_park_now_timed_out_ps_parks_held_and_exits_0(
    pnow: dict[str, Any],
) -> None:
    # tp#1868 B5: `park -g -N` on a timed-out ps parks with the hold lease, exit 0.
    world: World = pnow["world"]
    world.ps_queue = [PsTimedOut()]
    assert cli.main(["park", "-g", "-N"]) == 0
    assert not world.texts
    row = _pnow_row()
    lease = daemon.hold_lease(config.load_config(), NOW)
    assert (row.prompt, row.fire_at, row.prompt_held_since) == (NOW_PROMPT, lease, NOW)
    [(title, message)] = pnow["notes"]
    assert title == "⏳ prompt held" and "could not be read (machine under load)" in message


def test_paste_guard_park_now_held_prompt_is_silent_on_the_daemons_first_pass(
    pnow: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The park notice already went out: the daemon's next held pass does not repeat it."""
    world: World = pnow["world"]
    world.screen = fixture_screen("draft_one_line")
    assert cli.main(["park", "-g", "-N"]) == 0
    daemon_notes: list[str] = []
    monkeypatch.setattr(daemon, "notify", lambda title, msg, channels: daemon_notes.append(title))
    monkeypatch.setattr(usage, "read_usage", lambda label: None)
    monkeypatch.setattr(time, "time", lambda: NOW + 300)
    report = daemon.DaemonReport()
    with Store() as store:
        daemon._deliver_attached_prompts(
            store,
            config.load_config(),
            report,
            False,
            {SID: world.live()},
            paster=lambda target, text, claim: guarded_paste(
                pnow["deps"], target, text, ledger=LEDGER, claim=claim
            ),
            still_alive=lambda sid: True,
        )
    assert report.attached_held == [f"{SID[:8]}:input_not_empty"] and not daemon_notes
    world.screen = fixture_screen("empty_idle")
    monkeypatch.setattr(time, "time", lambda: NOW + 600)
    with Store() as store:
        daemon._deliver_attached_prompts(
            store,
            config.load_config(),
            daemon.DaemonReport(),
            False,
            {SID: world.live()},
            paster=lambda target, text, claim: guarded_paste(
                pnow["deps"], target, text, ledger=LEDGER, claim=claim
            ),
            still_alive=lambda sid: True,
        )
    assert world.texts == [NOW_PROMPT] and daemon_notes == ["⏳ parked prompt delivered"]


def test_paste_guard_park_now_types_although_a_key_was_just_pressed(
    pnow: dict[str, Any],
) -> None:
    world: World = pnow["world"]
    world.frontmost, world.key_idle, world.focused = True, 1.0, TAB
    assert cli.main(["park", "-g", "-N"]) == 0
    assert world.texts == [NOW_PROMPT] and world.focus_reads == 0


def test_paste_guard_park_now_panel_path_reads_the_registry_once(pnow: dict[str, Any]) -> None:
    assert cli.main(["park", "-g", "-N"]) == 0
    # The resolver's one read; the paste's only read is revalidate's, inside the tab lock.
    assert pnow["reads"] == {"adapter": 1, "deps": 1}


def test_paste_guard_park_now_falls_back_to_find_live_without_a_resolved_live(
    pnow: dict[str, Any],
) -> None:
    world: World = pnow["world"]
    cfg = config.load_config()
    code = park._park_now(cfg, _pnow_row(), None, NOW_PROMPT, NOW, pnow["deps"])
    assert code == 0 and world.texts == [NOW_PROMPT]
    assert pnow["reads"]["deps"] == 2  # find_live, then revalidate


def test_paste_guard_park_now_partial_exits_1_and_is_not_reparked(
    pnow: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    world: World = pnow["world"]
    world.send_result = ("", "partial")
    assert cli.main(["park", "-g", "-N"]) == 1
    assert world.texts == [NOW_PROMPT]
    row = _pnow_row()
    assert row.prompt is None and row.fire_at == 0 and row.prompt_held_since == 0
    want = f"prompt pasted but not submitted in {SID[:8]} — press Return in that tab"
    assert pnow["notes"] == [("⏳ prompt not submitted", want)]
    assert f"error: {want}" in capsys.readouterr().err


def test_paste_guard_park_now_session_gone_exits_1(
    pnow: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    world: World = pnow["world"]
    world.registered = False  # left between the panel's registry read and the lock
    assert cli.main(["park", "-g", "-N"]) == 1
    assert not world.texts
    row = _pnow_row()
    assert row.prompt is None and row.fire_at == 0
    err = capsys.readouterr().err
    assert f"session {SID[:8]} is no longer live (not_running)" in err
    assert [t for t, _m in pnow["notes"]] == ["⏳ park failed"]


def test_paste_guard_park_now_stale_tab_exits_1(
    pnow: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    world: World = pnow["world"]
    world.tab_tty = "/dev/ttys099"
    assert cli.main(["park", "-g", "-N"]) == 1
    assert not world.texts and world.screen_reads == 0
    assert _pnow_row().fire_at == 0
    assert f"could not type into session {SID[:8]}'s tab" in capsys.readouterr().err
