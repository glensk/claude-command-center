"""``ccc continue-session``: start, late launch claims and the composed model part."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from continuestub import (
    PARENT,
    SID,
    _Adapter,
    _archived,
    _claim_or_accept,
    _Clock,
    _handoff_text,
    _Harness,
    _model_file,
    _only_transfer,
    _outside,
    _transfers,
    _World,
)

from command_center import cli, continue_session, handoff_doc
from command_center.store import Store

# ------------------------------------------------- late launch (tp#2449 D1/D2)


def _claim_active_target() -> str:
    """The successor's late tab runs ``start-job``: it claims the active transfer's draft."""
    with Store() as store:
        active = store.active_transfer(SID)
        assert active is not None
        assert store.claim_draft(active.target_session)
        return active.transfer_id


def _grace_states(harness: _Harness, monkeypatch: pytest.MonkeyPatch, claim_at: int) -> list[str]:
    """Wrap the harness ``_sleep``: record the active transfer's state at every sleep and
    claim its draft on sleep number *claim_at* (1-based; 0 = never). A sleep taken while the
    transfer is still ``prepared`` is a grace sleep (the accept wait runs on ``opened``)."""
    states: list[str] = []
    inner = continue_session._sleep

    def _sleep(seconds: float) -> None:
        with Store() as store:
            active = store.active_transfer(SID)
        states.append(active.state if active is not None else "")
        if len(states) == claim_at:
            _claim_active_target()
        inner(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    del harness
    return states


def test_late_launch_claim_on_first_grace_poll_opens_and_finalizes(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(a) the ladder said "" but the tab claimed the draft during the grace: launched."""
    harness.launcher = ""
    states = _grace_states(harness, monkeypatch, claim_at=1)
    assert harness.start() == 0
    assert states[0] == "prepared" and states.count("prepared") == 1  # one grace sleep
    transfer = _only_transfer()
    assert transfer.state == "finalized" and transfer.launcher == "unconfirmed"
    assert transfer.target_launched_at > 0 and not _archived(transfer.target_session)
    out = capsys.readouterr()
    assert "claimed its draft" in out.err and "launcher: unconfirmed" in out.err
    assert "(unconfirmed); waiting for it to accept" in out.out and "finalized:" in out.out
    assert "could not open a terminal tab" not in out.err


def test_late_launch_already_claimed_when_the_launcher_returns(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(b) the draft is claimed before ``_launch`` returns "": no grace sleep at all."""

    def _launch(target: str, *, timeout: float) -> str:
        del timeout
        harness.launches.append(target)
        _claim_active_target()
        return ""

    monkeypatch.setattr(continue_session, "_launch", _launch)
    states = _grace_states(harness, monkeypatch, claim_at=0)
    assert harness.start() == 0
    assert "prepared" not in states  # zero grace sleeps
    transfer = _only_transfer()
    assert transfer.state == "finalized" and transfer.launcher == "unconfirmed"
    assert not _archived(transfer.target_session)
    assert "(unconfirmed); waiting for it to accept" in capsys.readouterr().out


@pytest.mark.parametrize(("wait", "waited"), [((), 30.0), (("-w", "10"), 10.0)])
def test_late_launch_never_claimed_fails_after_the_grace(
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    wait: tuple[str, ...],
    waited: float,
) -> None:
    """(c) never claimed: FAILED + archived after the grace, which never outlasts ``-w``."""
    harness.launcher = ""
    assert harness.start(*wait) == 1
    assert harness.clock == waited  # the grace, bounded by the accept window
    assert continue_session.LATE_LAUNCH_GRACE_S == 30
    transfer = _only_transfer()
    assert transfer.state == "failed" and transfer.failure == "launch: no terminal tab"
    assert not transfer.launcher
    assert _archived(transfer.target_session)
    err = capsys.readouterr().err
    assert "could not open a terminal tab" in err and "claimed its draft" not in err


@pytest.mark.parametrize(
    ("wait", "env", "bound"),
    [((), None, 30.0), (("-w", "10"), None, 10.0), ((), "45", 45.0), (("-w", "20"), "45", 20.0)],
)
def test_launch_timeout_is_clamped_to_the_accept_wait(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    wait: tuple[str, ...],
    env: str | None,
    bound: float,
) -> None:
    """B3a: the AppleScript launch bound is 30 s (or ``CCC_LAUNCH_TIMEOUT_S``), never more
    than the ``-w`` accept window left, so launch + late-launch grace stay inside it."""
    from command_center import terminal

    if env is not None:
        monkeypatch.setenv(terminal.LAUNCH_TIMEOUT_ENV, env)
    assert harness.start(*wait) == 0
    assert harness.launch_timeouts == [bound]


def test_launch_timeout_clamp_never_drops_below_one_second() -> None:
    """A deadline already passed still hands the launch a positive bound (≥ 1 s)."""
    assert continue_session._launch_timeout(continue_session._monotonic() - 5) == 1.0


def test_late_launch_claim_between_last_poll_and_withdraw_opens(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(d) the claim lands after the grace's last poll: the withdraw loses, not FAILED."""
    real = Store.withdraw_draft
    withdrawn: list[bool] = []

    def _claim_first(self: Store, session_id: str) -> bool:
        assert self.claim_draft(session_id)
        withdrawn.append(real(self, session_id))
        return withdrawn[-1]

    monkeypatch.setattr(Store, "withdraw_draft", _claim_first)
    harness.launcher = ""
    harness.accept_on_sleep = False
    assert harness.start("-w", "4") == continue_session.EXIT_WAITING
    assert withdrawn == [False]
    transfer = _only_transfer()
    assert transfer.state == "opened" and transfer.launcher == "unconfirmed"
    assert not _archived(transfer.target_session)


def test_late_launch_zero_grace_checks_once_without_sleeping(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(e) ``CCC_RELAY_LATE_LAUNCH_S=0``: one store check, no sleep: today's behaviour."""
    monkeypatch.setenv(continue_session.LATE_LAUNCH_ENV, "0")
    polls: list[str] = []  # every grace poll refreshes the start heartbeat first
    real = Store.heartbeat_transfer

    def _counted(self: Store, transfer_id: str, pid: int, now: int) -> bool:
        polls.append(transfer_id)
        return real(self, transfer_id, pid, now)

    monkeypatch.setattr(Store, "heartbeat_transfer", _counted)
    harness.launcher = ""
    assert harness.start() == 1
    assert harness.clock == 0.0 and len(polls) == 1
    transfer = _only_transfer()
    assert transfer.state == "failed" and _archived(transfer.target_session)


def test_late_launch_shared_cancel_only_when_the_withdraw_won(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shared store on: a won withdraw cancels the op; a lost one (claimed) never does."""
    cancels: list[str] = []
    monkeypatch.setattr(continue_session, "_shared_on", lambda: True)
    monkeypatch.setattr(continue_session, "_reserve_before_launch", lambda *_a: None)

    def _cancel(_store: Store, tid: str) -> None:
        cancels.append(tid)

    monkeypatch.setattr(continue_session, "_shared_cancel", _cancel)
    monkeypatch.setenv(continue_session.LATE_LAUNCH_ENV, "0")
    harness.launcher = ""
    assert harness.start() == 1
    failed = _only_transfer()
    assert failed.state == "failed" and cancels == [failed.transfer_id]

    real = Store.withdraw_draft

    def _claim_first(self: Store, session_id: str) -> bool:
        self.claim_draft(session_id)
        return real(self, session_id)

    monkeypatch.setattr(Store, "withdraw_draft", _claim_first)
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    opened = next(t for t in _transfers() if t.state == "opened")
    assert opened.launcher == "unconfirmed" and cancels == [failed.transfer_id]


def _launch_script(harness: _Harness, launchers: list[str]) -> Any:
    """A ``_launch`` returning *launchers* in turn (the last one repeats)."""

    def _launch(target: str, *, timeout: float) -> str:
        del timeout
        harness.launches.append(target)
        return launchers[min(len(harness.launches), len(launchers)) - 1]

    return _launch


def test_late_launch_relaunch_claimed_in_the_grace_finalizes(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(f) the relaunch after a dead first successor gets the same grace."""
    monkeypatch.setattr(
        continue_session, "_launch", _launch_script(world.harness, ["iterm_api", ""])
    )

    def script(w: _World) -> None:
        if len(w.harness.launches) < 2:
            return  # the first successor never starts: dead:never-started
        _claim_or_accept(w)  # the second tab is late, but it claims its draft

    world.script = script
    assert world.harness.start() == 0
    first, second = _transfers()
    assert first.state == "failed" and first.failure == "aborted: successor dead: never-started"
    assert second.state == "finalized" and second.launcher == "unconfirmed"
    assert not _archived(second.target_session)


def test_late_launch_relaunch_never_claimed_fails_and_withdraws(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(f) the relaunch's "" with no claim: the second transfer fails like a first launch."""
    monkeypatch.setattr(
        continue_session, "_launch", _launch_script(world.harness, ["iterm_api", ""])
    )
    assert world.harness.start() == 1
    by_target = {t.target_session: t for t in _transfers()}
    first, second = (by_target[target] for target in world.harness.launches)
    assert first.failure == "aborted: successor dead: never-started"
    assert second.state == "failed" and second.failure == "launch: no terminal tab"
    assert world.harness.clock >= continue_session.LAUNCH_GRACE_S + 30  # + the late grace
    assert _archived(second.target_session)


def test_late_launch_real_accept_in_the_grace_finalizes(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(g) debate O6: the late tab claims AND accepts (the real PREPARED → OPENED → ACCEPTED
    CAS) during the grace; ``start`` finalizes it and prints no "opened" line."""
    harness.launcher = ""
    harness.accept_on_sleep = False
    inner = continue_session._sleep

    def _sleep(seconds: float) -> None:
        with Store() as store:
            active = store.active_transfer(SID)
            if active is not None and active.state == "prepared":
                assert store.claim_draft(active.target_session)
                assert store.accept_transfer(active.transfer_id, 1) is not None
        inner(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    assert harness.start() == 0
    transfer = _only_transfer()
    assert transfer.state == "finalized" and transfer.launcher == "unconfirmed"
    assert transfer.opened_at and transfer.accepted_at and transfer.finalized_at
    assert not _archived(transfer.target_session)
    out = capsys.readouterr().out
    assert "opened:" not in out and "finalized:" in out


def test_late_launch_opened_rerun_never_withdraws(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(h) debate O2: an OPENED re-run whose relaunch returns "" leaves the draft alone."""
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    withdraws: list[str] = []

    def _withdraw(_self: Store, sid: str) -> bool:
        withdraws.append(sid)
        return True

    monkeypatch.setattr(Store, "withdraw_draft", _withdraw)
    harness.launcher = ""
    assert harness.start() == 1
    assert harness.clock == continue_session.LATE_LAUNCH_GRACE_S
    assert not withdraws
    transfer = _only_transfer()
    assert transfer.state == "opened" and transfer.launcher == "iterm_api"
    with Store() as store:
        job = store.get(transfer.target_session)
    assert job is not None and job.draft and not job.archived
    assert harness.launches == [transfer.target_session] * 2


def test_timeout_leaves_both_open_and_a_retry_reuses_the_transfer(harness: _Harness) -> None:
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (first,) = store.transfers_of(SID)
        assert first.state == "opened"
        source = store.get(SID)
        assert source is not None and not source.handed_off_to
    harness.accept_on_sleep = True
    assert harness.start() == 0
    with Store() as store:
        (again,) = store.transfers_of(SID)
        assert again.transfer_id == first.transfer_id and again.state == "finalized"
    assert harness.launches == [first.target_session] * 2  # still a draft: relaunched


def test_retry_with_a_different_handoff_names_the_field(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    harness.file.write_text(_handoff_text(**{"Current state": "changed"}), encoding="utf-8")
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING  # tp#2172 D6: no refusal
    assert "ignored from this call: handoff text" in capsys.readouterr().err


def test_rerun_after_acceptance_finalizes(harness: _Harness) -> None:
    from command_center.transfer_store import ACCEPTED

    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        store.transition_transfer(transfer.transfer_id, ACCEPTED, 1)
    assert harness.start("-w", "0") == 0
    with Store() as store:
        assert store.transfers_of(SID)[0].state == "finalized"
    assert len(harness.launches) == 1


def test_start_composes_a_three_section_model_part_with_the_facts(
    harness: _Harness,
) -> None:
    harness.file.write_text(_model_file(), encoding="utf-8")
    assert harness.start() == 0
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        stored = Path(transfer.handoff_path).read_text(encoding="utf-8")
        job = store.get(transfer.target_session)
    assert job is not None and job.lean_start  # tp#1681 L7w: lean_start successor
    found = handoff_doc.sections(stored)
    assert "AIM (done-condition): tp#1 shipped" in found["goal and done-condition"]
    assert "[ ] sub-goal: test" in found["goal and done-condition"]
    assert found["first steps"] == "mine: First steps"
    assert "predecessor transcript" in found["current state"].lower()
    assert transfer.facts_snapshot
    from command_center import handoff_facts

    path = handoff_facts.facts_dir(SID) / f"{transfer.facts_snapshot[:12]}.json"
    assert path.exists() and oct(path.stat().st_mode & 0o777) == "0o600"
    assert job is not None and f"continue-session facts {SID}" in (job.prompt or "")
    assert "Decide before restarting" in (job.prompt or "")


FIXTURE_4901 = Path(__file__).parent / "fixtures" / "model_part_4901.md"


def _model_bodies_in(stored: str, kept: str) -> int:
    """The chars of *kept*'s model bodies, each found as the END of its section in *stored*
    (code facts come first in a section)."""
    found, part = handoff_doc.sections(stored), handoff_doc.parse_model_file(kept)
    assert part.ok, part.errors
    for title, body in part.sections.items():
        assert found[" ".join(title.lower().split())].endswith(body), title
    return sum(len(body) for body in part.sections.values())


def test_start_overlong_model_part_cut_with_sidecar(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2172 D1: a 4,901-char part is cut to the cap, never refused; the full text is a
    0600 sidecar next to the handoff and the successor's preamble names it."""
    raw = FIXTURE_4901.read_text(encoding="utf-8")
    assert handoff_doc.model_chars(raw) == 4901
    harness.file.write_text(raw, encoding="utf-8")
    assert harness.start() == 0
    err = capsys.readouterr().err
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        job = store.get(transfer.target_session)
    stored = Path(transfer.handoff_path).read_text(encoding="utf-8")
    kept, full = handoff_doc.fit_model_part(raw)
    assert full == raw and _model_bodies_in(stored, kept) <= handoff_doc.MODEL_MAX_CHARS
    assert handoff_doc.CONTINUED in stored
    sidecar = Path(transfer.handoff_path).with_name(f"{transfer.transfer_id}.model-full.md")
    assert sidecar.read_text(encoding="utf-8") == raw
    assert oct(sidecar.stat().st_mode & 0o777) == "0o600"
    assert f"note: model part 4901 chars, cut to 2500; full text in {sidecar}" in err
    prompt = " ".join(((job and job.prompt) or "").split())
    assert f"its full text is at {sidecar}" in prompt and "ends with `continued`" in prompt
    model = handoff_doc.parse_model_file(raw)
    assert transfer.prompt_sha256 == handoff_doc.model_digest(model, transfer.facts_snapshot)


def test_start_overlong_identical_rerun_reuses_transfer(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """Objection 4: the digest is the UNCUT part's, so the same over-long file twice is ONE
    transfer (the retry match), never a "differs" note or a second transfer."""
    harness.file.write_text(FIXTURE_4901.read_text(encoding="utf-8"), encoding="utf-8")
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (first,) = store.transfers_of(SID)
    stored = Path(first.handoff_path).read_bytes()
    capsys.readouterr()
    harness.accept_on_sleep = True
    assert harness.start() == 0
    err = capsys.readouterr().err
    with Store() as store:
        (again,) = store.transfers_of(SID)
    assert again.transfer_id == first.transfer_id and again.state == "finalized"
    assert again.prompt_sha256 == first.prompt_sha256
    assert "ignored from this call" not in err and "with different" not in err
    assert Path(first.handoff_path).read_bytes() == stored


def test_start_short_model_part_byte_identical(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """A part at most the cap is composed exactly as before tp#2172: no sidecar, no note, the
    document is the plain compose of the uncut part."""
    room = handoff_doc.MODEL_MAX_CHARS - len("mine: Current state") - len("mine: First steps")
    harness.file.write_text(
        _model_file(**{"Decisions and constraints": "d" * room}), encoding="utf-8"
    )
    kept, full = handoff_doc.fit_model_part(harness.file.read_bytes())
    assert full == "" and kept == harness.file.read_text(encoding="utf-8")
    assert harness.start() == 0
    assert "cut to" not in capsys.readouterr().err
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        job = store.get(transfer.target_session)
    stored = Path(transfer.handoff_path).read_text(encoding="utf-8")
    assert not list(Path(transfer.handoff_path).parent.glob("*.model-full.md"))
    assert handoff_doc.CONTINUED not in stored
    assert "model part below was cut" not in ((job and job.prompt) or "")
    from command_center import handoff_facts

    snap = json.loads(
        (handoff_facts.facts_dir(SID) / f"{transfer.facts_snapshot[:12]}.json").read_text(
            encoding="utf-8"
        )
    )
    model = handoff_doc.parse_model_file(harness.file.read_bytes())
    composed = handoff_doc.compose_checked(model, snap, ref=SID, model_path="<unused>")[1]
    assert stored == composed.text


def test_an_eleven_kb_model_part_is_cut_not_refused(harness: _Harness) -> None:
    """Over the 10 KB byte cap too: the cut part passes, the digest is the full text's."""
    harness.file.write_text(_model_file(**{"Current state": "y" * 11000}), encoding="utf-8")
    assert harness.start() == 0
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
    sidecar = Path(transfer.handoff_path).with_name(f"{transfer.transfer_id}.model-full.md")
    assert len(sidecar.read_text(encoding="utf-8")) > 11000


def test_exit_model_too_long_never_returned() -> None:
    """tp#2172 D1: no code path returns EXIT_MODEL_TOO_LONG (kept as a constant only)."""
    import ast

    tree = ast.parse(Path(continue_session.__file__).read_text(encoding="utf-8"))
    returned = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Return)
        and isinstance(node.value, ast.Name)
        and node.value.id == "EXIT_MODEL_TOO_LONG"
    ]
    assert returned == []
    assert continue_session.EXIT_MODEL_TOO_LONG == 2
    assert not hasattr(continue_session, "ModelPartTooLong")


def test_handoff_cap_allows_a_part_at_the_cap(harness: _Harness) -> None:
    room = handoff_doc.MODEL_MAX_CHARS - len("mine: Current state") - len("mine: First steps")
    harness.file.write_text(
        _model_file(**{"Decisions and constraints": "d" * room}), encoding="utf-8"
    )
    assert harness.start() == 0


def test_handoff_cap_never_refuses_the_identical_rerun_of_a_stored_transfer(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transfer stored before the cap (or under a higher one) keeps its exit-3 retry."""
    harness.file.write_text(_model_file(**{"Current state": "s" * 3000}), encoding="utf-8")
    monkeypatch.setattr(handoff_doc, "MODEL_MAX_CHARS", 10_000)
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    monkeypatch.setattr(handoff_doc, "MODEL_MAX_CHARS", 2500)
    harness.accept_on_sleep = True
    assert harness.start() == 0


def test_handoff_cap_counts_no_template_comments() -> None:
    assert (
        handoff_doc.model_chars_error("<!-- " + "c" * 9000 + " -->\n## First steps\n\nok\n") == ""
    )


def test_preamble_keys_point_to_keyed_facts_only() -> None:
    """tp#1681 L3c: keyed facts pointers, no unkeyed ``facts -j``, no re-claim instruction."""
    transfer = type(
        "T", (), {"source_session": "src-1", "transfer_id": "t9", "handoff_path": "/h.md"}
    )()
    flat = " ".join(continue_session.preamble(transfer, "work", "/t.jsonl").split())
    assert "ccc continue-session facts src-1 -k <key>" in flat
    assert "facts src-1 -j" not in flat and " -j" not in flat
    assert "claim" not in flat.lower()
    assert "ccc continue-session accept t9" in flat
    assert "Last reply" not in flat  # only a planned break's successor shows it


def test_preamble_carries_the_auto_accept_gate() -> None:
    """tp#2326 D1/D2: the hook accepts only a prompt with the head and ``transfer <id>``."""
    from command_center import hooks

    assert continue_session.HANDOFF_PROMPT_HEAD == hooks.HANDOFF_PROMPT_HEAD
    transfer = type(
        "T", (), {"source_session": "src-1", "transfer_id": "t9", "handoff_path": "/h.md"}
    )()
    text = continue_session.preamble(transfer, "work", "")
    assert text.startswith(hooks.HANDOFF_PROMPT_HEAD + "src-1 ")
    assert "transfer t9" in text
    assert "launch profile" not in text and "(account work), transfer t9." in text
    flat = " ".join(text.split())
    head = continue_session.AUTO_ACCEPT_HEAD.format(transfer="t9")
    assert f"FIRST, unless a ccc hook note on this prompt reads `{head}`" in flat


def test_preamble_names_the_launch_profile_only_when_set() -> None:
    def _transfer(profile: str) -> Any:
        return type(
            "T",
            (),
            {
                "source_session": "src-1",
                "transfer_id": "t9",
                "handoff_path": "/h.md",
                "launch_profile": profile,
            },
        )()

    named = continue_session.preamble(_transfer("route"), "work", "")
    assert "(account work, launch profile route), transfer t9." in named
    bare = continue_session.preamble(_transfer(""), "work", "")
    assert "launch profile" not in bare and "(account work), transfer t9." in bare


def test_waiting_then_a_ledger_change_then_the_same_start_reuses_the_transfer(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import handoff_facts

    harness.file.write_text(_model_file(), encoding="utf-8")
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (first,) = store.transfers_of(SID)
        stored = Path(first.handoff_path).read_text(encoding="utf-8")
    assert first.facts_snapshot

    def _no_recollection(*_a: object, **_k: object) -> None:
        raise AssertionError("a retry must reuse the stored snapshot, not collect again")

    monkeypatch.setattr(handoff_facts, "collect", _no_recollection)
    with Store() as store:  # the ledger moves on: sub-goals and AIM facts differ now
        store.set_subgoals(SID, ["something else"])
    harness.accept_on_sleep = True
    assert harness.start() == 0
    with Store() as store:
        (again,) = store.transfers_of(SID)
    assert again.transfer_id == first.transfer_id and again.state == "finalized"
    assert again.facts_snapshot == first.facts_snapshot
    assert Path(again.handoff_path).read_text(encoding="utf-8") == stored


def test_a_retry_with_another_model_file_still_names_the_digest(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.file.write_text(_model_file(), encoding="utf-8")
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    harness.file.write_text(_model_file(**{"First steps": "different"}), encoding="utf-8")
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING  # tp#2172 D6: no refusal
    assert "ignored from this call: handoff text" in capsys.readouterr().err


def test_a_transfer_from_before_snapshots_keeps_the_whole_document_path(
    harness: _Harness,
) -> None:
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (first,) = store.transfers_of(SID)
        store.conn.execute(
            "UPDATE transfers SET facts_snapshot = NULL, prompt_sha256 = ?",
            (handoff_doc.validate(harness.file.read_bytes()).sha256,),
        )
        store.conn.commit()
    harness.accept_on_sleep = True
    assert harness.start() == 0
    with Store() as store:
        assert store.transfers_of(SID)[0].transfer_id == first.transfer_id


def test_start_refuses_from_another_shell(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    del harness
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    assert cli.main(["continue-session", "start", "-A", "private", "-f", "x", "-s", SID]) == 1
    assert capsys.readouterr().err


@pytest.mark.parametrize("outside", [True, False])
def test_outside_finalized_text_names_source_and_successor(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outside: bool,
) -> None:
    """Regression: ``start -X`` told its caller, another shell, that ITS session was handed
    off and must stop. The text inside the source stays byte-identical."""
    if outside:
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        monkeypatch.setattr(continue_session, "_sleep", _Clock(harness, grow_until=0).sleep)
        monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
        assert cli.main(_outside("-s", SID)) == 0
    else:
        assert harness.start() == 0
    line = capsys.readouterr().out.splitlines()[-1]
    transfer = _only_transfer()
    tid, target = transfer.transfer_id, transfer.target_session
    tail = (
        f"the source session {SID} is handed off and its tab closes once it is idle."
        if outside
        else "this session is handed off and closes after this turn. Make no further tool calls."
    )
    assert line == f"finalized: session {target} accepted transfer {tid}; {tail}"
    # the relay hook that runs `start -X` reads the transfer id with this pattern
    assert re.findall(r"\btransfer (t[0-9a-f]{12})\b", line) == [tid]


def test_start_refuses_while_work_is_in_flight(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_adapter = continue_session._adapter()  # noqa: SLF001
    assert isinstance(harness_adapter, _Adapter)
    harness_adapter.transcript = PARENT
    assert harness.start() == 1
    assert "work is still in flight" in capsys.readouterr().err
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_start_drain_with_work_in_flight_exits_1_and_creates_no_transfer(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_adapter = continue_session._adapter()  # noqa: SLF001
    assert isinstance(harness_adapter, _Adapter)
    harness_adapter.transcript = PARENT
    assert harness.start("-D", "0") == 1
    out = capsys.readouterr()
    assert "in flight: NOT clear" in out.out and "subagent  a1" in out.out
    assert "work is still in flight after 0s — no transfer started" in out.err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_start_drain_clear_proceeds_and_says_the_accept_wait(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start("-D", "5") == 0
    out = capsys.readouterr()
    assert "finalized" in out.out and "in flight" not in out.out
    assert "accept wait: 420s (effective -w)" in out.err
    with Store() as store:
        assert store.transfers_of(SID)[0].state == "finalized"


@pytest.mark.parametrize(
    ("wait", "drain", "timeouts", "expected"),
    [
        (420, 0, [], 420),  # 540 - 0 - 0 - 30 = 510: untouched
        (420, 30, [15.0, 6.0], 420),  # 459: untouched
        (420, 60, [120.0, 120.0], 210),  # 540 - 60 - 240 - 30
        (420, 60, [120.0, 120.0, 120.0], 120),  # 90 → the 120 s floor
        (500, 30, [25.5], 454),  # 454.5 → whole seconds
        (60, 0, [], 60),  # an explicit smaller -w is kept, even below the floor
        (0, 60, [120.0] * 4, 0),
    ],
)
def test_effective_wait_clamps_to_the_tool_cap(
    wait: int, drain: int, timeouts: list[float], expected: int
) -> None:
    assert continue_session.effective_wait(wait, drain, timeouts) == expected


def test_start_clamps_the_accept_wait_by_the_provider_timeouts(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from command_center import config

    quiet = [sys.executable, "-c", 'print(\'{"version": 1, "facts": []}\')']
    specs: list[dict[str, object]] = [
        {"argv": quiet, "name": "a", "timeout_s": 120, "optional": True},
        {"argv": quiet, "name": "b", "timeout_s": 100, "optional": True},
    ]
    cfg = config.Config(handoff_facts=specs)
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    assert harness.start("-D", "40") == 0
    assert "accept wait: 250s (effective -w)" in capsys.readouterr().err  # 540-40-220-30


@pytest.mark.parametrize("value", ["61", "-1", "x"])
def test_start_drain_out_of_range_is_a_usage_error(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "start", "-A", "private", "-D", value])
    assert exc.value.code == 2
    assert "-D/--drain" in capsys.readouterr().err


def test_start_help_lists_drain(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "start", "-h"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "-D, --drain SECONDS" in out or "-D SECONDS, --drain SECONDS" in out
    assert "timeout 600000" in out


def test_start_refuses_an_invalid_handoff(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.file.write_text("# nothing\n", encoding="utf-8")
    assert harness.start() == 1
    assert "missing section" in capsys.readouterr().err
    assert harness.launches == []
