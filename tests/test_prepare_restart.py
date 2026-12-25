"""``ccc prepare-restart``: the verdict, the refusals, the way back and the headless work.

The park runs for real on :mod:`parkstub`'s fake machine (one working session) beside one
idle session; tp, the headless executors and the clock are :mod:`windowstub`'s, the
same-boot resume runs on :mod:`resumestub`'s.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import resumestub
from bridgestub import SID, TAB, fixture_screen, turn_end, user
from parkstub import BOOT, NOW, Machine, waiting_session
from tpfake import NO_DATABASE
from windowstub import ZRH, Fake

from command_center import cli, config, tp_database
from command_center import prepare_restart as pr
from command_center import reboot_headless as rh
from command_center import reboot_park as rp
from command_center import reboot_resume as rr
from command_center import update_window as uw
from command_center.adapters import claude as claude_adapter
from command_center.snapshot import PsRow
from command_center.tab_titles import ItermPane, uuid_of

IDLE = "00000000-0000-4000-8000-00000000d003"
IDLE_PID = 5000
IDLE_TTY = "/dev/ttys042"
IDLE_TAB = "DDDD-EEEE-FFFF"


class Desk:  # pylint: disable=too-many-instance-attributes  # one knob per check
    """A working and an idle session, and the knobs of the last look."""

    def __init__(self, machine: Machine, tmp: Path):
        self.machine = machine
        self.fake = Fake(tmp, NOW)
        self.fake.root = machine.root
        self.idle = dataclasses.replace(
            machine.world.live(), session_id=IDLE, pid=IDLE_PID, cwd="/work/notes"
        )
        self.lives = [self.idle]
        self.idle_screen: Any = fixture_screen("empty_idle")
        self.busy = {SID: "mid-turn (busy)"}
        self.conversations: dict[str, str] = {}
        self.stray: list[str] = []
        self.refusal = ""
        self.env: dict[str, str] = {}
        self.resume = resumestub.Machine(root=machine.root, boot=BOOT, wall=NOW)
        self.on_sleep: Callable[[], None] = lambda: None

    def bridge(self) -> Any:
        world = self.machine.world
        bridge = world.deps()
        bridge.discover = lambda: [world.live(), *self.lives]
        bridge.ps_table = lambda: {
            **world.table(),
            IDLE_PID: PsRow(1, IDLE_TTY.removeprefix("/dev/"), "S", "claude"),
        }
        bridge.panes = lambda: [*(world.panes() or []), ItermPane(IDLE_TAB, IDLE_TTY, "idle")]
        bridge.screen = lambda tab: (
            world.screen if uuid_of(tab) == uuid_of(TAB) else self.idle_screen
        )
        return bridge

    def _sleep(self, seconds: float) -> None:
        self.machine.world.sleep(seconds)
        self.fake.now += timedelta(seconds=seconds)
        self.on_sleep()

    def deps(self) -> pr.PrepareDeps:
        park = self.machine.deps()
        park.bridge = self.bridge
        park.activity = lambda entry: self.busy.get(str(entry["session_id"]), "")
        park.conversation = lambda entry: self.conversations.get(str(entry["session_id"]), "")
        park.now = lambda: self.fake.now
        park.sleep = self._sleep
        resume = self.resume.deps()
        resume.transfer = rr.ResumeDeps().transfer  # the store the park's transfers are in
        resume.ccc = self.machine.ccc
        resume.reopen_check = lambda _entry: rr.ReopenCheck(self.refusal)
        resume.headless = self.fake.deps().headless
        return pr.PrepareDeps(
            park=park,
            resume=resume,
            tick=self.fake.deps(),
            strays=lambda: self.stray,
            env=self.env,
        )

    def run(self, *argv: str) -> int:
        args = cli.build_parser().parse_args(["prepare-restart", *argv])
        return pr.run(args, self.deps())

    def manifests(self) -> list[Path]:
        return [p for p, _ in rr.open_manifests(self.machine.root)]

    def edit(self, change: Callable[[dict[str, Any]], None]) -> None:
        (path,) = self.manifests()
        data = rp.load_manifest(path)
        change(data)
        rp.write_manifest(path, data)


@pytest.fixture(name="desk")
def _desk(machine: Machine, tmp_path: Path) -> Desk:
    desk = Desk(machine, tmp_path)
    # the park names its own generation: the handoff goes where the request says
    machine.write_handoff = lambda sid=SID: _handoff(desk, sid)  # type: ignore[method-assign]
    return desk


def _handoff(desk: Desk, sid: str) -> None:
    (path,) = desk.manifests()
    rp.handoff_path(desk.machine.root, path.stem, sid).write_text(
        f"<!-- ccc reboot-park {path.stem} -->\n# Handoff\n## Current state\nx\n", encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
# The verdict
# --------------------------------------------------------------------------- #
def test_all_clean_is_safe_and_records_the_wait(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    """The one path to SAFE: a clean park, an empty input box, headless ready."""
    assert desk.run("-w", "60") == 0
    out = capsys.readouterr().out
    assert pr.SAFE in out and pr.SAFE_ADVICE in out and pr.NOT_REOPENED in out
    (path,) = desk.manifests()
    data = rp.load_manifest(path)
    states = {e["session_id"]: e["state"] for e in data["entries"]}
    assert states == {SID: rp.ST_PANE_CLOSED, IDLE: rp.ST_IDLE_SKIPPED}
    end = NOW + timedelta(minutes=60)
    assert uw._parse_instant(data["window_end"]) == end  # pylint: disable=protected-access
    assert data["reopen_idle"] is True and data["hold_token"] == "tok-1"
    assert desk.fake.holds == [(end.astimezone(ZRH) + timedelta(hours=1), pr.HOLD_REASON)]


def _no_receipt(data: dict[str, Any]) -> None:
    data["entries"][0].pop("exit_receipt")


def _draft(d: Desk) -> None:
    d.idle_screen = fixture_screen("draft_one_line")


def _unreadable(d: Desk) -> None:
    d.idle_screen = None


def _census_fails(d: Desk) -> None:
    d.fake.answers["list -n -j"] = (1, "", "boom")


def _late(d: Desk) -> None:
    d.lives.append(
        dataclasses.replace(d.idle, session_id="99999999-0000-4000-8000-000000000001", pid=5001)
    )


def _dialog(d: Desk) -> None:
    d.lives[0] = dataclasses.replace(d.idle, raw_status="waiting")


@pytest.mark.parametrize(
    ("spoil", "kind"),
    [
        (_draft, "draft"),
        (_unreadable, "box"),
        (lambda d: d.edit(_no_receipt), "handoff"),
        (_census_fails, "headless"),
        (lambda d: d.conversations.update({IDLE: "no transcript"}), "conversation"),
        (lambda d: setattr(d, "refusal", "its folder is gone"), "reopen"),
        (_late, "unknown"),
        (lambda d: setattr(d, "stray", ["a claude process without a record"]), "stray"),
        (lambda d: d.busy.update({IDLE: "mid-turn (busy)"}), "working"),
        (_dialog, "waiting"),
        (lambda d: setattr(d.machine.world, "alive", True), "reopened"),
        (lambda d: setattr(d.fake, "now", NOW + timedelta(hours=5)), "window"),
        (lambda d: setattr(d.fake, "boot", resumestub.NEW_BOOT), "boot"),
        (lambda d: d.edit(lambda m: m.update(resume={"started_at": "x"})), "resume"),
    ],
)
def test_status_says_not_yet_and_changes_nothing(
    desk: Desk, capsys: pytest.CaptureFixture[str], spoil: Callable[[Desk], Any], kind: str
) -> None:
    """Whatever happens after SAFE must turn ``-s`` to NOT YET, without a write."""
    assert desk.run() == 0
    capsys.readouterr()
    spoil(desk)
    (path,) = desk.manifests()
    before, texts = path.read_bytes(), list(desk.machine.world.texts)
    assert desk.run("-s", "-j") == 1
    result = json.loads(capsys.readouterr().out)
    assert result["verdict"] == pr.NOT_YET
    assert kind in {p["kind"] for p in result["problems"]}
    assert path.read_bytes() == before and desk.machine.world.texts == texts


def test_a_draft_names_its_tab_and_is_never_printed(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    """Typed text in an idle tab stops the first verdict too; only its length is shown."""
    _draft(desk)
    drawn = json.loads(
        (Path(__file__).parent / "fixtures/composer/draft_one_line.json").read_text("utf-8")
    )
    typed = [w for w in json.dumps(drawn).split() if len(w) > 6 and w.isalpha()]
    assert desk.run() == 1
    out = capsys.readouterr().out
    assert out.count(pr.NOT_YET) == 1 and f"{IDLE[:8]} notes ttys042: typed text is waiting" in out
    assert not [w for w in typed if w in out]


def test_a_session_without_a_handoff_is_degraded_never_safe(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.machine.obeys = False
    assert desk.run("-d", "1") == 1
    out = capsys.readouterr().out
    assert pr.NOT_YET in out and "the bare facts only" in out and not desk.machine.killed


class Waiters:
    """Three Ghostty sessions, registry ``shell``, whose background shells only wait: judged
    by the park's real activity rule on real records, transcripts and process lists."""

    SIDS = [f"00000000-0000-4000-8000-00000000e00{n}" for n in range(3)]

    def __init__(self, desk: Desk, home: Path, monkeypatch: pytest.MonkeyPatch):
        self.desk, self.home = desk, home
        self.shells: dict[int, list[tuple[int, str]]] = {}
        self.drafts: dict[str, Any] = {}
        self.on_read: Callable[[], None] = lambda: None
        desk.lives = []
        with desk.machine.world.store() as store:
            for n, sid in enumerate(self.SIDS):
                self.runs(n)
                desk.lives.append(
                    dataclasses.replace(
                        desk.idle,
                        session_id=sid,
                        pid=6000 + n,
                        cwd="/repo",
                        raw_status="shell",
                        config_dir=str(home),
                    )
                )
                store.ensure(sid, cwd="/repo")
                store.update_fields(sid, term_backend="ghostty", term_tty=self.tty(n))
        monkeypatch.setattr(config, "claude_config_dirs", lambda *_a: {"main": home})
        monkeypatch.setattr(claude_adapter, "_children_map", lambda: self.shells)
        plain_deps, plain_bridge = desk.deps, desk.bridge

        def bridge() -> Any:
            got = plain_bridge()
            table = got.ps_table()
            for n in range(3):
                table[6000 + n] = PsRow(1, self.tty(n).removeprefix("/dev/"), "S+", "claude")
            got.ps_table = lambda: table
            got.draft_screen = self._read
            return got

        def deps() -> pr.PrepareDeps:
            got = plain_deps()
            got.park.activity = lambda entry: (
                rp._default_activity(entry)  # pylint: disable=protected-access
                if entry["session_id"] in self.SIDS
                else desk.busy.get(str(entry["session_id"]), "")
            )
            return got

        monkeypatch.setattr(desk, "bridge", bridge)
        monkeypatch.setattr(desk, "deps", deps)

    @staticmethod
    def tty(n: int) -> str:
        return f"/dev/ttys06{n}"

    def _read(self, tty: str) -> Any:
        if tty == self.tty(1):
            self.on_read()
        return self.drafts.get(tty, fixture_screen("empty_idle"))

    def runs(self, n: int, *more: str, tail: tuple[dict[str, Any], ...] = ()) -> None:
        """Session *n* runs its two waits and *more* in the background."""
        sid = self.SIDS[n]
        waits = [f"tp wake-wait -S {sid}", f"~/.claude/hooks/cc-keepwarm.sh 3000 /p/{sid}.jsonl"]
        _entry, self.shells[6000 + n] = waiting_session(
            self.home, [*waits, *more], *tail, sid=sid, pid=6000 + n
        )

    def record(self, n: int, text: str) -> None:
        (self.home / "sessions" / f"{6000 + n}.json").write_text(text, encoding="utf-8")

    def problems(self, capsys: pytest.CaptureFixture[str]) -> list[tuple[str, str, str]]:
        """``(kind, session, text)`` of every problem of ``-s``."""
        capsys.readouterr()
        rc = self.desk.run("-s", "-j")
        result = json.loads(capsys.readouterr().out)
        assert (rc == 0) is (result["verdict"] == pr.SAFE) is (not result["problems"])
        return [(p["kind"], p["session_id"], p["text"]) for p in result["problems"]]


@pytest.fixture(name="waiters")
def _waiters(desk: Desk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Waiters:
    return Waiters(desk, tmp_path / "waits", monkeypatch)


def test_sessions_that_only_wait_are_safe(
    waiters: Waiters, capsys: pytest.CaptureFixture[str]
) -> None:
    """Three idle tabs with only their waits running: "cannot read its input box (the session
    is busy)" kept the verdict at NOT YET for good."""
    assert waiters.desk.run() == 0, capsys.readouterr().out
    out = capsys.readouterr().out
    assert pr.SAFE in out and "3 idle tab(s)" in out
    assert waiters.problems(capsys) == []


def _record(text: str) -> Callable[[Waiters], None]:
    return lambda w: w.record(1, text)


@pytest.mark.parametrize(
    ("spoil", "kind", "says"),
    [
        (
            lambda w: w.drafts.update({w.tty(1): fixture_screen("draft_one_line")}),
            "draft",
            "typed text is waiting",
        ),
        (lambda w: w.runs(1, "make deploy"), "working", "make deploy"),
        (lambda w: w.runs(1, tail=(user("go on"),)), "working", "mid-turn"),
        (_record("{"), "working", "unreadable"),
        (_record(json.dumps({"sessionId": Waiters.SIDS[1]})), "working", "status missing"),
        (lambda w: w.drafts.update({w.tty(1): None}), "box", "leave the tab open"),
        # a turn begins (and even ends again) while the box is read
        (
            lambda w: setattr(w, "on_read", lambda: w.runs(1, tail=(user("go on"),))),
            "box",
            "mid-turn",
        ),
        (
            lambda w: setattr(w, "on_read", lambda: w.runs(1, "true")),
            "box",
            "in flight",
        ),
        (
            lambda w: setattr(w, "on_read", lambda: w.runs(1, tail=(user("x"), *turn_end()))),
            "box",
            "a turn ran",
        ),
    ],
)
def test_a_waiting_session_with_anything_else_is_not_safe(
    waiters: Waiters,
    capsys: pytest.CaptureFixture[str],
    spoil: Callable[[Waiters], None],
    kind: str,
    says: str,
) -> None:
    """Exactly the spoiled one of the three is listed, and never told to close its tab."""
    assert waiters.desk.run() == 0
    spoil(waiters)
    ((got, sid, text),) = waiters.problems(capsys)
    assert (got, sid) == (kind, Waiters.SIDS[1]) and says in text
    assert "close" not in text


def test_the_close_advice_is_only_for_a_tab_that_would_not_reopen(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tab closed by hand does not come back: a reopening one is to stay open."""
    assert desk.run() == 0
    _unreadable(desk)
    for refusal, advice in (("", "leave the tab open"), ("its folder is gone", "then close it")):
        desk.refusal = refusal
        capsys.readouterr()
        assert desk.run("-s", "-j") == 1
        problems = json.loads(capsys.readouterr().out)["problems"]
        (text,) = [p["text"] for p in problems if p["kind"] == "box"]
        assert advice in text


def test_records_and_processes_the_session_list_cannot_show(tmp_path: Path) -> None:
    """A broken record of a live process and a ``claude`` in a tab without a record are
    found; leftovers of dead processes, headless runs and children of a session are not."""
    folder = tmp_path / "sessions"
    folder.mkdir()
    (folder / "10.json").write_text(json.dumps({"sessionId": "a", "pid": 10}), encoding="utf-8")
    (folder / "11.json").write_text("{", encoding="utf-8")
    (folder / "12.json").write_text("{", encoding="utf-8")
    (folder / "13.json").write_text(json.dumps({"pid": 13}), encoding="utf-8")
    problems, known = pr.unreadable_records(
        [tmp_path, tmp_path / "absent"], lambda pid: pid != 12, lambda _s: None
    )
    assert known == {10}
    assert [p.split(" is ")[0].rsplit("/", 1)[1] for p in problems] == ["11.json", "13.json"]
    table = {
        10: PsRow(1, "ttys001", "S", "claude"),
        20: PsRow(10, "ttys001", "S", "claude mcp serve"),
        21: PsRow(1, "ttys002", "S", "claude --resume x"),
        22: PsRow(1, "ttys003", "S", "claude -p hello"),
        23: PsRow(1, "??", "S", "claude"),
        24: PsRow(1, "ttys004", "S", "vim claude.md"),
    }
    found = pr.unrecorded_processes(table, known, lambda _pid: None)
    assert len(found) == 1 and "/dev/ttys002 (pid 21)" in found[0]
    assert pr.unrecorded_processes({}, known, lambda _pid: None)


# --------------------------------------------------------------------------- #
# Refusals, rehearsal, dry run
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("block", "argv", "says"),
    [
        (lambda d: d.env.update(CLAUDECODE="1"), (), "this is a Claude session"),
        (lambda d: d.fake.manifest("old", created=NOW, reopen_idle=True), (), "already open"),
        (lambda d: setattr(d.fake, "drill", True), (), "drill is armed"),
        (lambda d: setattr(d.fake, "token", None), (), "hold"),
        (
            lambda d: d.fake.__dict__.update(token=None, no_hold="refused: database is locked"),
            (),
            "database is locked",
        ),
        (lambda d: None, ("-o", "nobody"), "no open Claude session nobody"),
    ],
)
def test_a_refusal_leaves_nothing_parked(
    desk: Desk,
    capsys: pytest.CaptureFixture[str],
    block: Callable[[Desk], Any],
    argv: tuple[str, ...],
    says: str,
) -> None:
    block(desk)
    before = desk.manifests()
    assert desk.run(*argv) == 1
    assert says in capsys.readouterr().err
    assert desk.manifests() == before
    assert not desk.machine.world.texts and not desk.machine.killed


@pytest.mark.parametrize("argv", [("-w", "10"), ("-w", "660"), ("-d", "0"), ("-s", "-o", "x")])
def test_impossible_times_and_mixes_are_usage_errors(desk: Desk, argv: tuple[str, ...]) -> None:
    assert desk.run(*argv) == 2 and not desk.fake.holds


def test_a_rehearsal_is_never_safe_and_leaves_the_rest_alone(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-o``: other sessions, stray processes and headless work are out of scope."""
    desk.stray = ["a claude process without a record"]
    desk.fake.answers["list -n -j"] = (0, json.dumps([{"name": "w1"}]), "")
    assert desk.run("-o", SID, "-w", "25", "-d", "10") == 0
    out = capsys.readouterr().out
    assert pr.REHEARSAL in out and pr.SAFE not in out
    (path,) = desk.manifests()
    data = rp.load_manifest(path)
    assert [e["session_id"] for e in data["entries"]] == [SID]
    assert data["headless_only"] == {"launches": [], "workers": []}
    assert not [c for c in desk.fake.calls if "-w" in c or "-l" in c]  # no checkpoint request


def test_dry_run_sorts_the_sessions_and_changes_nothing(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.env["CLAUDECODE"] = "1"
    assert desk.run("-n", "-j") == 0
    result = json.loads(capsys.readouterr().out)
    got = {k: [e["session_id"] for e in result[k]] for k in ("handoff", "reopen", "refused")}
    assert got == {"handoff": [SID], "reopen": [IDLE], "refused": []}
    assert result["refusals"] and not desk.fake.holds and not desk.manifests()
    assert not desk.machine.world.texts and not desk.machine.world.screen_reads


@pytest.mark.parametrize(
    ("raw", "activity", "text"),
    [
        ("busy", "mid-turn (busy)", "waiting for the end of its turn"),
        (
            "shell",
            "in flight: a background Bash task shell is running [b1: run the tests]",
            "waiting for its background work: a background Bash task shell is running "
            "[b1: run the tests]",
        ),
    ],
)
def test_a_pending_session_says_what_it_waits_for(
    desk: Desk, capsys: pytest.CaptureFixture[str], raw: str, activity: str, text: str
) -> None:
    """Attempt 1 said "end of its turn" for minutes to a session whose turn was over."""
    desk.machine.world.status = raw
    desk.busy = {SID: activity}
    desk.run("-d", "1", "-w", "20")
    lines = [line for line in capsys.readouterr().out.splitlines() if ": waiting for" in line]
    assert lines and all(line.endswith(f": {text}") for line in lines if SID[:8] in line)


# --------------------------------------------------------------------------- #
# The way back
# --------------------------------------------------------------------------- #
def _interrupt(desk: Desk) -> Path:
    """A park interrupted (Ctrl-C) while it waits for the working session's turn."""
    desk.machine.world.status = "busy"

    def stop() -> None:
        raise KeyboardInterrupt

    desk.on_sleep = stop
    assert desk.run() == pr.EXIT_INTERRUPTED
    desk.on_sleep = lambda: None
    (path,) = desk.manifests()
    assert rp.load_manifest(path)["phase"] == "parking"
    return path


def test_undo_after_an_interrupted_park_asks_and_closes_nobody(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    """The session is idle by now: a continued park would type into it and close it."""
    path = _interrupt(desk)
    desk.machine.world.status = "idle"
    desk.resume.live = {SID, IDLE}
    assert desk.run("-u") == 0
    assert "BACK TO NORMAL" in capsys.readouterr().out
    assert not desk.machine.world.texts and not desk.machine.killed and not desk.machine.closed
    data = rp.load_manifest(path)
    assert data["phase"] == "done" and desk.resume.released == ["tok-1"]
    assert desk.run("-s") == 1 and "nothing is prepared" in capsys.readouterr().err


def test_without_a_tp_database_it_prepares_and_goes_back_without_a_hold(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    """No tp call on the way (hold, census, reservation, release) may block such a Mac."""
    desk.fake.token, desk.fake.no_hold = None, tp_database.MISSING
    desk.fake.answers["dispatch hold -s"] = NO_DATABASE
    desk.machine.tp.absent = desk.resume.tp.absent = True
    assert desk.run() == 0
    out = capsys.readouterr().out
    assert out.count(pr.NO_HOLD) == 1 and pr.SAFE in out
    (path,) = desk.manifests()
    data = rp.load_manifest(path)
    assert data["hold_token"] is None and "hold_until" not in data
    assert data[rr.HOLD_NOTE] == f"none taken: {tp_database.MISSING}"
    assert data["entries"][0]["reservation"]["state"] == "no_database"
    assert desk.run("-s") == 0
    desk.resume.live = {SID, IDLE}
    capsys.readouterr()
    assert desk.run("-u") == 0
    assert f"tp hold: none taken: {tp_database.MISSING}" in capsys.readouterr().out
    assert rp.load_manifest(path)["phase"] == "done"
    assert not desk.resume.released and not desk.fake.releases


def test_ctrl_c_before_the_manifest_gives_the_hold_back(desk: Desk) -> None:
    deps = desk.deps()

    def snapshot() -> str:
        raise KeyboardInterrupt

    deps.park.snapshot = snapshot
    assert pr.prepare(deps, [], 20, 240)[0] == pr.EXIT_INTERRUPTED
    assert desk.fake.releases == ["tok-1"] and not desk.manifests()


def test_one_owner_at_a_time(
    desk: Desk, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``-u`` against a running tick is refused, a tick against ``-u`` waits without an
    error, and once a resume has begun no park touches the manifest again."""
    assert desk.run() == 0
    (path,) = desk.manifests()
    before = path.read_bytes()
    tick, resume_deps = desk.fake.deps(), desk.deps().resume

    def tick_resume(manifest: Path) -> tuple[int, dict[str, Any] | str]:
        with monkeypatch.context() as patch:
            patch.setattr(rr, "ResumeDeps", lambda: resume_deps)
            return uw._default_resume(manifest)  # pylint: disable=protected-access

    tick.resume = tick_resume
    desk.fake.now = NOW + timedelta(hours=5)
    with rp.park_lock(path.parent):
        assert desk.run("-u") == 1
        assert "refused" in capsys.readouterr().err
        rc, record = uw.tick(tick)
        assert rc == 0 and record["manifests"][0]["action"] == "wait"
    assert path.read_bytes() == before
    desk.edit(lambda m: m.update(resume={"started_at": "x"}))
    with pytest.raises(RuntimeError, match="has begun"):
        rp.park(desk.deps().park, generation=path.stem)
    desk.fake.now, desk.resume.live = NOW, {SID}
    uw.tick(tick)
    assert desk.fake.parks == [] and rp.load_manifest(path)["resume"]["mode"] == rr.MODE_SAME_BOOT


# --------------------------------------------------------------------------- #
# Headless work once the hold is released
# --------------------------------------------------------------------------- #
def _checkpointed(kind: str, **ident: Any) -> dict[str, Any]:
    return {"kind": kind, "outcome": rh.DONE_CHECKPOINT, "detail": "checkpoint", **ident}


def test_a_relay_owned_worker_starts_once_and_a_requeued_launch_stays_open(desk: Desk) -> None:
    """Of three checkpointed entries only the worker nobody else owns is started, once."""
    gone, back = resumestub.SID_A, resumestub.SID_B
    path = resumestub._manifest(  # pylint: disable=protected-access
        desk.machine.root,
        [
            resumestub._entry(gone, rp.ST_IDLE_SKIPPED),  # pylint: disable=protected-access
            resumestub._clean(desk.resume, back),  # pylint: disable=protected-access
        ],
    )
    data = rp.load_manifest(path)
    data["reopen_idle"] = True
    data["headless"] = {
        "entries": [
            _checkpointed(rh.KIND_WORKER, worker="alone", generation=1),
            _checkpointed(rh.KIND_WORKER, worker="owned", generation=1),
            _checkpointed(rh.KIND_LAUNCH, launch=7, attempt="a1"),
        ]
    }
    rp.write_manifest(path, data)
    owners = [{"name": "alone", "owner_session": gone}, {"name": "owned", "owner_session": back}]
    desk.fake.answers.update(
        {
            "list -n -j": (0, json.dumps(owners), ""),
            "reboot-checkpoint -s": (
                0,
                json.dumps([{"worker": w["name"], "overseer": "relay"} for w in owners]),
                "",
            ),
            "reboot-checkpoint -r": (0, '{"result": "recovered", "successor": "alone-2"}', ""),
        }
    )
    deps = desk.resume.deps()
    deps.headless = desk.fake.deps().headless
    for _ in range(2):
        rr.resume(deps, manifest=path)
    after = rp.load_manifest(path)
    assert after["phase"] == "done"
    assert [i["state"] for i in after["resume"]["headless"]] == [
        rh.REC_RECOVERED,
        rh.REC_OWNER,
        rh.REC_OPEN,
    ]
    starts = [c for c in desk.fake.calls if "-r" in c]
    assert [c[1:5] for c in starts] == [["reboot-checkpoint", "-r", "-w", "alone"]]
    (note,) = desk.resume.notes
    assert "alone-2" in note and "headless launch 7, owner dispatcher: open" in note
