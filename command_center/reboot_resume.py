#!/usr/bin/env python3
"""``ccc reboot-resume`` — bring back the sessions ``ccc reboot-park`` parked, as NEW sessions.

tp#3247 B4, reworked by B5c: a parked session comes back as a NEW session started from its
handoff — the deferred ``continue-session`` transfer the park prepared — never by reopening
the old conversation and never by typing a prompt into a session. One run takes the
recovery lock (``<root>/.resume.lock``; a concurrent run is refused), RELOADS every manifest
under it before any side effect, and walks every manifest that is not ``done`` (``-m PATH``:
just that one). Two modes per manifest:

* **post-reboot** — the boot id differs from the manifest's (:func:`reboot_park.
  compare_boots`; or ``-f``, refused for a ``reopen_idle`` manifest without a proven
  restart). Not comparable ids are an error of that manifest, nothing touched. The terminal
  backend (config ``launcher``: ``ghostty``; ``term-open``: the terminal its ``probe -j``
  names, tp#3467 B8d; else ``iterm``) is resolved ONCE per tick
  (tp#3396 B3) and pins the app start, the probe and every child launch. When an entry
  still needs an interactive successor (a headless-only generation never does), that app is
  made ready first (tp#3247 B11): not running → started ONCE with
  ``/usr/bin/open -g -b <bundle id>`` (argv, no shell; a failed start backs off, per
  backend: :data:`START_STATE`), then the launch path is proven on that backend's rungs only
  (:func:`terminal.iterm_probe_pane` / :func:`terminal.ghostty_probe_pane`), whose pane is
  closed by its own id after the readback (never a tmux window, never a stray shell tab).
  Not ready inside the tick → ``not_ready`` in the result, exit :data:`EXIT_NOT_READY`,
  nothing opened. Every entry's successor is launched, unless its old UUID is live again
  (``live_found``).
* **same boot** — no restart happened (B5 calls it after the window; only a manifest whose
  park finished, ``phase = parked``). Successors of sources with a clean-exit receipt are
  launched; the requests and deferred transfers of sources still alive are aborted
  (``left_running``); a salvage source launches only once its exit is confirmed.

**Offer or launch** (:attr:`ResumeDeps.start_successors`): by default no successor is started.
Everything up to the authorization is the same; then one tab shows the handoff's start line
(``ccc continue-session status <transfer> -l``) and the user starts the successor. What this
text says about launching applies with ``start_successors=True``, and to following a launch
that is already under way. Only ``ccc prepare-restart -u`` typed by the user sets it, and only
such a run opens its tabs with ``launch -y``.

An offering run first settles (:meth:`Resumer.settle`): clock, exit proof, reservation and
authorization of every entry, before the terminal is asked, and nothing opened. So a terminal
that never gets ready delays only the tabs. An ``authorized`` handoff is never aborted for its
age: after :data:`INCIDENT_AFTER` it is ``offered`` without a tab. A launch under way is
followed; one that nobody claimed and nobody drives goes back to ``authorized``
(:func:`_default_wait_again`) and is offered: at once when it has no successor row, after
:data:`INCIDENT_AFTER` when its draft may still be claimed.

Per entry (``entry["resume"]``), each state written durably before the next side effect:

* ``pending`` — not launched or offered yet (``reason`` says what it waits for).
* ``offer_intent`` — recorded BEFORE the tab with the start line opens. A recorded refusal is
  tried again (:data:`MAX_LAUNCH_ATTEMPTS` in all), an attempt without an answer (a crash)
  exactly once more, an uncertain answer never.
* ``offered`` — the handoff waits, authorized and with its reservation, for the start line;
  the notification names the line, tab or not (``reason``: :data:`OFFER_NO_TAB`,
  :data:`OFFER_UNSURE`; :data:`OFFER_OLD_OPEN`: the old session was open after the
  authorization, which gives up nothing and opens no tab).
* ``launch_intent`` — recorded BEFORE ``ccc continue-session launch -V <backend> <transfer>``
  runs (``-V``: the successor opens in a tab of the tick's backend only, never tmux;
  tp#3247 B11, tp#3396 B3). A
  retry reconciles the transfer's fixed target and its draft claim: only a PROVEN unclaimed
  launch (still ``authorized``, or ``prepared`` with no successor row) is launched again; a
  draft that may have been opened but is not claimed stays put (``reason``
  ``launch_unconfirmed``) — no second tab, no second prompt. A tab that provably opened
  nothing (no tab, draft unclaimed, its withdraw won) puts the transfer back to
  ``authorized`` (tp#3247 B11b, ``transfer_store.reauthorize_unopened``): the next pass of
  the SAME run relaunches it (same transfer, same fixed target), counted by
  :data:`MAX_LAUNCH_ATTEMPTS`; after the last such attempt the handoff is ``offered``.
* ``launched`` — the target claimed its draft (``target_launched_at``).
* ``accepted`` — the transfer is accepted AND the target's first prompt was seen
  (:func:`continue_session.first_turn_seen`); tab creation and ``SessionStart`` prove
  neither.
* ``live_found`` — the old UUID is live (Q1, settled): its deferred transfer is aborted
  first, no successor, no kill; the notification names the incident.
* ``left_running`` — same boot, the source is still alive: its transfers aborted.
* ``incident`` — still unresolved :data:`INCIDENT_AFTER` after the generation's first
  recovery attempt, or a launched transfer that failed: terminal, its transfer aborted,
  the evidence kept, never replayed — so the generation always finishes.
* ``blocked`` — cannot be launched (refused account, no transfer, route drift, …).

Which transfer an entry launches:

* **clean** — a manifest v2 entry with the park's clean-exit receipt: the transfer is
  authorized (:meth:`TransferStoreMixin.authorize_transfer`) with that receipt only.
* **degraded** — a ``salvage_deferred`` entry: launched only after the source's exit is
  confirmed (a changed boot, or the old pid gone on the same boot) and the route is
  revalidated by ``launch``; the stored prompt opens with the degraded-recovery note.
* **exit unconfirmed** (tp#3247 B10b) — a ``salvage_pending_resume`` entry: the park kept
  its clean transfer deferred (``exit_unconfirmed``: a validated handoff without exit proof)
  and stored no salvage transfer (one live transfer per source), only its ``salvage_key``.
  After a boot change the clean handoff is launched only while the transcript stamp still
  equals the acknowledgment's; a changed or unreadable stamp, or a source gone on the same
  boot, takes the salvage: the clean transfer is aborted FIRST, then ``continue-session start
  -s SID -A LABEL -L -F -H -K <salvage_key> -j`` prepares it and it is launched degraded (a
  failed prepare is an ``incident``). Without a restart and the source alive the live-source
  rule applies (the old UUID stays, no successor). The choice is recorded
  (``exit_unconfirmed_choice``) before anything is aborted or authorized.
* **legacy** — a rev-5 (version 1, B3) manifest has no transfer: only with positive
  source-exit evidence (the old pid gone after a boot change, or B3's ``exited`` /
  ``pane_closed`` whose pid B3 revalidated) and a valid handoff is one prepared
  (``continue-session start -L -G -K <generation>:<sid> -f <handoff>``) and launched;
  anything else ``blocked``.

tp#3247 B5i, tp's reboot reservation (:mod:`reboot_reservations`): after the source-liveness
check and before authorization or launch (the proven-unclaimed launch retry included), an
entry's transfer must hold a confirmed reservation — a pre-wiring v2, legacy or salvage one
gets it now, recorded ``late``; still unavailable, the entry waits and meets the two-hour
incident. A successor that already claimed its draft is reconciled without a new reserve
(its ``accept`` hook moves the claims). A lost preparation (``prep_key`` without a
transfer) is looked up by its key, source and generation validated. The terminal outcomes
``incident``, ``live_found``, ``left_running`` and ``blocked`` enqueue the release of every
recorded reservation of the entry (revoked clean transfers included) once the outcome is
saved; a transfer that can still accept keeps its protection, an accepted one is tp's.
Every non-dry run then drains the release queue (bounded), with or without an open
manifest; the drain never holds up an outcome, ``done`` or the hold release.

**Idle sessions** (manifest field ``reopen_idle``, a proven restart only): an
``idle_skipped`` entry comes back as the SAME conversation in its own tab, without any prompt
(:func:`terminal.resume_in_new_tab_outcome`; a ``never_prompted`` one opens empty under its
id). Without the field, or on the same boot, such an entry is settled untouched (``idle``).

* already live, handed off or marked done since it was recorded: settled (``idle``), no tab;
* a failed read-only check (:func:`_default_reopen_check`) or a missing conversation:
  ``blocked``, nothing opened;
* ``reopen_intent``: saved BEFORE the one open. An open that provably opened nothing goes
  back to ``pending`` (:data:`MAX_LAUNCH_ATTEMPTS`); any other one, a crash included, is
  never repeated and only looked for;
* ``reopened``: a ``claude`` process of that session id, started after the intent, on the
  opened tab, with the recorded account and folder, seen twice :data:`REOPEN_SETTLE_SEC`
  apart. Never proven within :data:`INCIDENT_AFTER`: ``incident``.

Each pass handles the handoff successors first, then opens every idle tab, then looks for
the proofs.

**One owner**: for a ``reopen_idle`` manifest a run takes the park lock first, then the
recovery lock (:func:`_owner_locks`), and reloads the manifests under both. Once its hold is
released, the headless work of such a park is named, never started: a checkpointed worker
nobody owns comes with the command that starts it again (:func:`reboot_headless.recover`;
``resume.headless``, one line each in the notification).

**One tick, one budget** (tp#3247 B11): starting the terminal app, the probe, opening successors and
awaiting their accepts all share :data:`TICK_SEC`. Opening a target is separate from
awaiting its accept: one ``launch`` waits at most :data:`OPEN_WAIT_SEC` (clamped to what is
left; under :data:`MIN_OPEN_SEC` left, the entry waits for the next tick), and later passes
reconcile the accept from the transfer store — one slow target never eats the budget.

When every entry is resolved: the tp hold is released with the manifest's token (a
transient failure is retried by the next run; a hold already expired or released is a
terminal result), ONE generation-keyed notification with clean / degraded / hard /
headless / incident / blocked counts, the start line of every offered handoff and the
verified interactive and headless summary, and the manifest is marked ``done``. The
notification's send intent is saved BEFORE the send (``resume.notify``):
a run that finds the intent without the ``sent`` stamp (a crash
between send and stamp, or a send that raised) records it ``ambiguous`` and never resends.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=too-many-lines  # one state machine, its seams and its entry point

import argparse
import fcntl
import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import reboot_headless as rh
from . import reboot_park as rp

if TYPE_CHECKING:
    from .bridge_target import BridgeDeps
    from .reboot_reservations import Reservations

#: Exit status when iTerm cannot open a tab yet (EX_TEMPFAIL: the next tick retries).
EXIT_NOT_READY = 75
#: The ONE budget of a run (tp#3247 B11): iTerm start, probe, opening and accept share it.
TICK_SEC = 300.0
#: Pause between two iTerm probes inside the tick (a just-started iTerm needs a moment).
PROBE_RETRY_SEC = 10.0
PASS_SEC = 10.0
#: Seconds one ``continue-session launch`` may spend opening its target (the AppleScript
#: rung's 30 s bound plus room); the accept is awaited by later passes, not by the call.
OPEN_WAIT_SEC = 45
#: Less than this left in the tick: no new launch starts, the next tick opens it.
MIN_OPEN_SEC = 15
#: iTerm2's bundle id and the argv that starts it in the background (no shell).
ITERM_BUNDLE = "com.googlecode.iterm2"
ITERM_START_ARGV = ("/usr/bin/open", "-g", "-b", ITERM_BUNDLE)
#: Ghostty's (``terminal.GHOSTTY_BUNDLE_ID``), the same way (tp#3396 B3).
GHOSTTY_BUNDLE = "com.mitchellh.ghostty"
GHOSTTY_START_ARGV = ("/usr/bin/open", "-g", "-b", GHOSTTY_BUNDLE)
#: The GUI backends a tick can pin (``terminal.BACKEND_ITERM`` / ``BACKEND_GHOSTTY``).
BACKEND_ITERM = "iterm"
BACKEND_GHOSTTY = "ghostty"
#: Per backend: the start argv, the process name ``pgrep -x`` looks for, the report field.
START_ARGV = {BACKEND_ITERM: ITERM_START_ARGV, BACKEND_GHOSTTY: GHOSTTY_START_ARGV}
PROCESS_NAME = {BACKEND_ITERM: "iTerm2", BACKEND_GHOSTTY: "ghostty"}
STARTED_FIELD = {BACKEND_ITERM: "iterm_started", BACKEND_GHOSTTY: "ghostty_started"}
APP_NAME = {BACKEND_ITERM: "iTerm", BACKEND_GHOSTTY: "Ghostty"}
#: The start back-off files under the manifest root, one per backend (not ``*.json``: never
#: a manifest). The iTerm name is unchanged from tp#3247 B11.
ITERM_STATE = ".iterm-start.state"
GHOSTTY_STATE = ".ghostty-start.state"
START_STATE = {BACKEND_ITERM: ITERM_STATE, BACKEND_GHOSTTY: GHOSTTY_STATE}
#: A failed start waits this long before the next try, doubling up to the cap.
ITERM_BACKOFF_SEC = 60.0
ITERM_BACKOFF_MAX_SEC = 1800.0
#: Launch calls of one entry left unclaimed (refused, or a tab that opened nothing) before it
#: gives up: an ``authorized`` handoff is offered, any other one blocked.
MAX_LAUNCH_ATTEMPTS = 3
#: A reopened session counts once its process is still there this long after the first look
#: (a refused ``--resume`` exits within seconds).
REOPEN_SETTLE_SEC = 10.0
#: An entry unresolved this long after the generation's first recovery attempt: incident.
INCIDENT_AFTER = timedelta(hours=2)
#: Hold releases tried in one run before a transient failure is left to the next run.
RELEASE_TRIES = 3
RELEASE_RETRY_SEC = 5.0

RS_PENDING = "pending"
RS_LAUNCH_INTENT = "launch_intent"
RS_LAUNCHED = "launched"
RS_ACCEPTED = "accepted"
RS_LIVE_FOUND = "live_found"
RS_LEFT_RUNNING = "left_running"
RS_INCIDENT = "incident"
RS_HEADLESS = "headless"
RS_BLOCKED = "blocked"
#: The park left the session alone (``idle_skipped``: not running) — nothing to launch.
RS_IDLE = "idle"
#: An idle session's tab may have been opened / is proven open (``reopen_idle``).
RS_REOPEN_INTENT = "reopen_intent"
RS_REOPENED = "reopened"
#: The tab with the handoff's start line may have been opened / the handoff waits for the user.
RS_OFFER_INTENT = "offer_intent"
RS_OFFERED = "offered"
#: Resume states no further pass changes.
RESOLVED = frozenset(
    {
        RS_ACCEPTED,
        RS_OFFERED,
        RS_LIVE_FOUND,
        RS_LEFT_RUNNING,
        RS_INCIDENT,
        RS_HEADLESS,
        RS_BLOCKED,
        RS_IDLE,
        RS_REOPENED,
    }
)
#: Outcomes that release every recorded reboot reservation of the entry (tp#3247 B5i).
RELEASING = frozenset({RS_INCIDENT, RS_LIVE_FOUND, RS_LEFT_RUNNING, RS_BLOCKED})

#: Why an ``offered`` entry has no proven tab (``""``: it has one).
OFFER_NO_TAB = "no tab opened"
OFFER_UNSURE = "tab not confirmed"
OFFER_OLD_OPEN = "old session open"

KIND_CLEAN = "clean"
KIND_DEGRADED = "degraded"
KIND_LEGACY = "legacy"

MODE_POST_REBOOT = "post_reboot"
MODE_SAME_BOOT = "same_boot"

#: B3 (version 1) park states whose pid B3 revalidated right before its SIGTERM.
LEGACY_EXITED = frozenset({rp.ST_EXITED, rp.ST_PANE_CLOSED})
#: Transfer states (``transfer_store``) of a launch under way or done.
_UNDER_WAY = frozenset({"prepared", "opened", "accepted", "finalized"})
#: ``continue-session launch`` refusals that waiting does not fix (``launch_refusal``).
_FATAL_LAUNCH = ("route drift", "launch: folder", "collision", "the stored first prompt")
#: Manifest key of an attended park without a tp hold: why none was taken.
HOLD_NOTE = "hold_note"
#: tp's hold for the whole Mac: no repo has this name, so it stops no landing.
HOLD_REPO = "none"
#: tp's terminal hold-release refusal: this hold is gone, another one runs. (A hold that
#: ended or expired before is no refusal: tp exits 0.)
_RELEASE_TERMINAL = ("the hold has another token",)
#: ``resume.hold_release`` of a hold whose release was given up; its last error follows.
_GAVE_UP = "gave up: "

#: What became of an unclaimed launch (:attr:`ResumeDeps.wait_again`): it waits for its start
#: line again / a ``launch`` drives it or its grace runs, ask later / it is no such launch.
PUT_BACK = "back"
PUT_LATER = "later"
PUT_NO = "no"


# --------------------------------------------------------------------------- #
# Seams
# --------------------------------------------------------------------------- #
def _default_backend() -> str:
    """The tick's GUI backend (:func:`terminal.gui_backend`): ``ghostty`` under ``launcher =
    "ghostty"``; under ``launcher = "term-open"`` the terminal its contract names
    (``probe -j``, tp#3467 B8d), and :class:`NotReady` when that is neither Ghostty nor
    iTerm2 (nothing touched, the next tick re-probes: never an iTerm guess); else ``iterm``
    (the ``tmux`` mode included: a reboot successor never opens in tmux)."""
    from . import terminal

    name = terminal.gui_backend()
    if name in (BACKEND_GHOSTTY, BACKEND_ITERM):
        return name
    raise NotReady(
        "the term-open launcher names no terminal ccc can resume into (probe -j: "
        f"{terminal.term_open_backend() or 'failed'}) — the next tick retries"
    )


def _default_probe(backend: str) -> str:
    """One probe pane on *backend*'s rungs only, closed by its own id after the readback;
    the rung that opened it (``""``: none — tmux is never tried). An unconfirmed Ghostty
    probe comes back flagged :func:`terminal.launch_uncertain` (not proof)."""
    from . import terminal

    if backend == BACKEND_GHOSTTY:
        launcher, pane, closed = terminal.ghostty_probe_pane()
        if launcher and not closed:
            print(f"warning: Ghostty probe terminal {pane or '?'} was not closed", file=sys.stderr)
        return launcher
    launcher, pane, closed_how = terminal.iterm_probe_pane()
    if launcher and not closed_how:
        print(f"warning: iTerm probe pane {pane} could not be closed", file=sys.stderr)
    return launcher


def _default_app_running(backend: str) -> bool:
    """Is *backend*'s app running for this user (``pgrep -x iTerm2`` / ``ghostty``)?"""
    try:
        proc = subprocess.run(  # noqa: S603  # fixed argv
            ["/usr/bin/pgrep", "-x", "-U", str(os.getuid()), PROCESS_NAME[backend]],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _default_start_app(backend: str) -> str:
    """``/usr/bin/open -g -b <bundle id>`` of *backend* (argv, no shell); ``""`` or why not."""
    try:
        proc = subprocess.run(  # noqa: S603  # fixed argv
            list(START_ARGV[backend]), capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"open failed: {type(exc).__name__}"
    if proc.returncode == 0:
        return ""
    last = (proc.stderr or proc.stdout or "").strip().splitlines()
    return (
        f"open exit {proc.returncode}: {last[-1][:200]}" if last else f"open exit {proc.returncode}"
    )


def _default_transfer(transfer_id: str) -> dict[str, Any] | None:
    """What resume needs of *transfer_id* (``None``: no such transfer), read-only.

    ``target_row`` is ``none`` / ``draft`` / ``claimed``; ``first_turn_seen`` is
    :func:`continue_session.first_turn_seen` (only once the draft was claimed)."""
    from .adapters.claude import ClaudeAdapter
    from .continue_session import first_turn_seen
    from .store import Store

    with Store() as store:
        transfer = store.get_transfer(transfer_id)
        if transfer is None:
            return None
        row = store.get(transfer.target_session)
        target_row = "none" if row is None else ("draft" if row.draft else "claimed")
        seen = target_row == "claimed" and first_turn_seen(store, ClaudeAdapter(), transfer)
    return {
        "transfer": transfer.transfer_id,
        "state": transfer.state,
        "failure": transfer.failure,
        "source_session": transfer.source_session,
        "target_session": transfer.target_session,
        "prompt_sha256": transfer.prompt_sha256,
        "launch_at": transfer.launch_at,
        "target_launched_at": transfer.target_launched_at,
        "accepted_at": transfer.accepted_at,
        "target_row": target_row,
        "first_turn_seen": bool(seen),
    }


def _default_authorize(transfer_id: str, generation: str, receipt: dict[str, Any]) -> str:
    """The deferred → authorized CAS (tp#3247 B5a); ``""`` or the refusal."""
    from .models import now_ms
    from .store import Store

    with Store() as store:
        return store.authorize_transfer(transfer_id, generation, receipt, now_ms())


def _default_wait_again(transfer_id: str) -> str:
    """Put a launch nobody claimed back to ``authorized`` (``Store.wait_again``), once its
    grace is over and no living ``launch`` drives it, as the daemon's sweep does."""
    from . import continue_session as cs
    from .adapters.claude import ClaudeAdapter
    from .handoff_sweep import HEARTBEAT_STALE_MS
    from .models import now_ms
    from .store import Store

    with Store() as store:
        transfer = store.get_transfer(transfer_id)
        if transfer is None or transfer.state not in ("prepared", "opened"):
            return PUT_NO
        row = store.get(transfer.target_session)
        if row is not None and not row.draft:
            return PUT_NO  # claimed
        now = now_ms()
        verdict = cs.successor_state(store, ClaudeAdapter(), transfer, now)
        if verdict == cs.STARTING:
            return PUT_LATER
        if not cs.unclaimed_handoff(transfer, verdict):
            return PUT_NO
        beat, pid = transfer.start_heartbeat_at, transfer.start_pid
        if beat and now - beat <= HEARTBEAT_STALE_MS and (not pid or rp.pid_alive(pid)):
            return PUT_LATER
        # A lost step: claimed or launched again since the read. The next pass reads it.
        return PUT_BACK if store.wait_again(transfer, now) else PUT_LATER


def run_tp_hold(*args: str) -> tuple[subprocess.CompletedProcess[str] | None, str]:
    """``tp hold none <args> -j``: ``(process, "")``, or ``(None, why)`` when it did not
    run (never raises)."""
    exe = shutil.which("tp")
    if not exe:
        return None, "tp not found"
    try:
        proc = subprocess.run(  # noqa: S603  # fixed argv, no argument is a shell word
            [exe, "hold", HOLD_REPO, *args, "-j"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"tp failed: {type(exc).__name__}"
    return proc, ""


def _default_release(token: str) -> str:
    """``tp hold none -x -t TOKEN``;``"released"`` or why not (never raises)."""
    proc, error = run_tp_hold("-x", "-t", token)
    if proc is None:
        return error
    if proc.returncode == 0:
        return "released"
    last = (proc.stderr or proc.stdout or "").strip().splitlines()
    return f"refused: {last[-1][:200]}" if last else f"refused: exit {proc.returncode}"


def release_terminal(result: str) -> bool:
    """Is *result* of :func:`_default_release` final? Released, or tp says the hold is gone
    (another token); anything else is transient."""
    return result == "released" or (
        result.startswith("refused:") and any(m in result for m in _RELEASE_TERMINAL)
    )


def _default_notify(message: str) -> None:
    """ONE push through the push hook, else the configured desktop channels."""
    from . import codex_login, config
    from .notify import notify

    if codex_login._push(message, Path.home()):  # pylint: disable=protected-access
        return
    notify("ccc reboot-resume", message, list(config.load_config().notify))


@dataclass(frozen=True)
class SessionProcess:
    """One live ``claude`` process of a session: who it is, where and on which account."""

    pid: int
    start: str  # the ``ps`` start stamp
    tty: str
    config_dir: str  # "" = the default account
    cwd: str
    backend: str  # the terminal app hosting it
    conflict: bool = False  # the registry cannot attribute it to one account


@dataclass(frozen=True)
class ReopenCheck:
    """The read-only checks before an idle session's tab opens."""

    refusal: str = ""
    cwd: str = ""  # where the launcher will run it
    new_session: bool = False  # it never had a conversation: ``--session-id``


def _default_session_processes(session_id: str) -> list[SessionProcess]:
    """Every live ``claude`` process of *session_id*: by the registry, and by its exact argv
    (a startup dialog can hold it before it registers). Raises when ``ps`` is unreadable."""
    from . import snapshot, terminal
    from .adapters.claude import ClaudeAdapter

    table = terminal.ps_table()
    if not table:
        raise RuntimeError("the process table is unreadable")
    listed = {
        live.pid: live
        for live in ClaudeAdapter().discover()
        if live.alive and live.session_id == session_id
    }
    found: list[SessionProcess] = []
    for pid, row in table.items():
        live = listed.get(pid)
        if live is not None:
            config_dir, cwd, conflict = live.config_dir, live.cwd, live.conflict
        elif session_id in row.command:
            full = snapshot.procargs_full(pid)
            if full is None or snapshot.claude_argv_session_id(full[1]) != session_id:
                continue
            config_dir, conflict = full[2].get("CLAUDE_CONFIG_DIR", ""), False
            cwd = snapshot.read_cwds([pid]).get(pid, "")
        else:
            continue
        found.append(
            SessionProcess(
                pid=pid,
                start=terminal.pid_start(pid),
                tty=terminal.pid_tty(pid, table),
                config_dir=config_dir,
                cwd=cwd,
                backend=terminal.hosting_backend(pid, table),
                conflict=conflict,
            )
        )
    return found


def _default_reopen_check(  # pylint: disable=too-many-return-statements  # one per refusal
    entry: dict[str, Any],
) -> ReopenCheck:
    """May *entry*'s idle session open on its recorded account and folder? Read-only: it
    grants no trust. A ``never_prompted`` session that got a conversation after all is
    checked and resumed like any other."""
    from . import accounts, core, repo_resolver, repos

    sid, label = str(entry["session_id"]), str(entry.get("account") or "")
    cwd, config_dir = str(entry.get("cwd") or ""), str(entry.get("config_dir") or "")
    unusable = accounts.account_unusable_reason(label)
    if unusable:
        return ReopenCheck(f"account {label or '?'}: {unusable}")
    if not config_dir or not accounts.same_config_dir(
        accounts.account_config_dir(label), config_dir
    ):
        return ReopenCheck(f"account {label}: it no longer points to the recorded directory")
    try:
        where = repos.launch_cwd(cwd)
    except repo_resolver.RepoHeld as exc:
        return ReopenCheck(f"its folder is held: {exc}")
    if not where or not os.path.isdir(where):
        return ReopenCheck(f"its folder is gone: {where or '?'}")
    transcript = rp.own_transcript(entry)
    empty = bool(entry.get(rp.NEVER_PROMPTED)) and transcript is None
    if transcript is None and not empty:
        return ReopenCheck(f"no transcript under its account {label}")
    # An empty session has no transcript to find: only that check is answered for it.
    blockers = core.resume_blockers(sid, cwd, config_dir, _NoTranscriptCheck() if empty else None)
    if blockers:
        return ReopenCheck(blockers[0])
    if not accounts.is_trusted(config_dir, where, ancestors=True):
        return ReopenCheck(f"its folder is not trusted on account {label}: {where}")
    return ReopenCheck(cwd=where, new_session=empty)


class _NoTranscriptCheck:  # pylint: disable=too-few-public-methods  # one adapter capability
    """The ``adapter`` of :func:`core.resume_blockers` for a session without a transcript."""

    @staticmethod
    def transcript_path(cwd: str, _session_id: str, _config_dir: str) -> Path:
        return Path(cwd)


def _default_reopen(entry: dict[str, Any], backend: str, new_session: bool) -> str:
    """Open *entry*'s session in one new *backend* tab, no prompt; the launcher's outcome."""
    from . import terminal

    return terminal.resume_in_new_tab_outcome(
        str(entry.get("cwd") or ""),
        str(entry["session_id"]),
        str(entry.get("config_dir") or ""),
        no_codex=bool(entry.get("no_codex")),
        launch_profile=str(entry.get("launch_profile") or ""),
        backend=backend,
        new_session=new_session,
    )


def _default_show_line(cwd: str, transfer: str, backend: str) -> str:
    """Open one *backend* tab that shows *transfer*'s start line; the launcher's outcome."""
    from . import terminal

    return terminal.start_line_tab(cwd, transfer, backend)


def _default_terminal_tty(terminal_id: str) -> str:
    from . import terminal

    return terminal.ghostty_terminal_tty(terminal_id)


def _default_closed_at(session_id: str) -> tuple[int, int]:
    """``(handed off at, marked done at)`` of the session's row in epoch ms (0 = not)."""
    from .store import Store

    with Store() as store:
        row = store.get(session_id)
    if row is None:
        return 0, 0
    handed = int(row.handed_off_at or 0) if row.handed_off_to else 0
    return handed, int(row.done_at or 0) if row.done else 0


def _default_reservations() -> Reservations:
    from .reboot_reservations import Reservations

    return Reservations()


@dataclass
class ResumeDeps:  # pylint: disable=too-many-instance-attributes  # one seam per side effect
    """Every side effect of ``ccc reboot-resume`` (replaced wholesale in tests)."""

    bridge: Callable[[], BridgeDeps] = rp._default_bridge  # pylint: disable=protected-access
    backend: Callable[[], str] = _default_backend
    probe: Callable[[str], str] = _default_probe
    app_running: Callable[[str], bool] = _default_app_running
    start_app: Callable[[str], str] = _default_start_app
    ccc: Callable[[list[str]], tuple[int, str, str]] = rp._default_ccc  # pylint: disable=protected-access
    transfer: Callable[[str], dict[str, Any] | None] = _default_transfer
    authorize: Callable[[str, str, dict[str, Any]], str] = _default_authorize
    account_label: Callable[[str], tuple[str, str]] = rp._default_account_label  # pylint: disable=protected-access
    pid_alive: Callable[[int], bool] = rp.pid_alive
    pid_start: Callable[[int], str] = rp._default_pid_start  # pylint: disable=protected-access
    release: Callable[[str], str] = _default_release
    notify: Callable[[str], None] = _default_notify
    boot_id: Callable[[], str] = rp.boot_id
    root: Callable[[], Path] = rp._default_root  # pylint: disable=protected-access
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    reservations: Reservations = field(default_factory=_default_reservations)
    #: False: a waiting handoff is only offered (a tab with its start line, ``show_line``).
    #: True: its successor is launched (only ``prepare-restart -u`` typed by the user).
    start_successors: bool = False
    show_line: Callable[[str, str, str], str] = _default_show_line
    #: An unclaimed launch back to waiting: :data:`PUT_BACK` / ``PUT_LATER`` / ``PUT_NO``.
    wait_again: Callable[[str], str] = _default_wait_again
    #: Reopening an idle session (``reopen_idle``): its checks, its one open, its proof.
    reopen_check: Callable[[dict[str, Any]], ReopenCheck] = _default_reopen_check
    reopen: Callable[[dict[str, Any], str, bool], str] = _default_reopen
    session_processes: Callable[[str], list[SessionProcess]] = _default_session_processes
    terminal_tty: Callable[[str], str] = _default_terminal_tty
    closed_at: Callable[[str], tuple[int, int]] = _default_closed_at
    headless: rh.HeadlessDeps = field(default_factory=rh.HeadlessDeps)
    extra: dict[str, Any] = field(default_factory=dict)


class NotReady(RuntimeError):
    """The terminal app cannot open a tab yet, the next tick retries. Never leaves
    :func:`resume`: its result says ``not_ready``."""


# --------------------------------------------------------------------------- #
# Manifests
# --------------------------------------------------------------------------- #
@contextmanager
def resume_lock(root: Path) -> Iterator[None]:
    """One recovery at a time (``flock`` on ``<root>/.resume.lock``; refuses when held)."""
    rp._ensure_dir(root)  # pylint: disable=protected-access
    fd = os.open(str(root / ".resume.lock"), os.O_RDWR | os.O_CREAT, rp.FILE_MODE)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another `ccc reboot-resume` is running") from exc
        yield
    finally:
        os.close(fd)


@contextmanager
def _owner_locks(root: Path, work: list[tuple[Path, dict[str, Any]]]) -> Iterator[bool]:
    """The recovery lock, behind the park lock when *work* holds a ``reopen_idle`` manifest
    (yields whether the park lock is held)."""
    if any(data.get(rp.REOPEN_IDLE) for _, data in work):
        with rp.park_lock(root), resume_lock(root):
            yield True
    else:
        with resume_lock(root):
            yield False


def open_manifests(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Every readable manifest under *root* that is not ``done`` (oldest first)."""
    found: list[tuple[Path, dict[str, Any]]] = []
    if not root.is_dir():
        return found
    for path in sorted(root.glob("*.json")):
        try:
            data = rp.load_manifest(path)
        except (OSError, ValueError):
            continue
        if data.get("phase") != "done":
            found.append((path, data))
    return found


def reopens(data: dict[str, Any], entry: dict[str, Any], mode: str | None) -> bool:
    """*entry* is an idle session this manifest reopens (after a restart, never without)."""
    return bool(
        mode == MODE_POST_REBOOT
        and data.get(rp.REOPEN_IDLE)
        and entry.get("state") == rp.ST_IDLE_SKIPPED
        and not entry.get("headless")
    )


def unsettled_sessions(root: Path | None = None) -> frozenset[str]:
    """The sessions an open ``reopen_idle`` manifest has not settled: only this module may
    open them (``ccc resume-halted`` leaves them alone)."""
    folder = root if root is not None else rp._default_root()  # pylint: disable=protected-access
    return frozenset(
        str(entry.get("session_id"))
        for _, data in open_manifests(folder)
        if data.get(rp.REOPEN_IDLE)
        for entry in data.get("entries", [])
        if (entry.get("resume") or {}).get("state", RS_PENDING) not in RESOLVED
    )


def mode_error(data: dict[str, Any], boot: str, force: bool) -> str:
    """Why this manifest must not be touched (``""``: no objection).

    Post-reboot mode counts as proof that the old sessions are gone, so ``-f`` cannot claim
    it for a manifest that reopens its idle sessions (``reopen_idle``)."""
    relation = rp.compare_boots(data.get("boot_id"), boot)
    if force:
        if data.get("reopen_idle") and relation != rp.BOOT_OTHER:
            return (
                "-f refused: this manifest reopens idle sessions and no restart is proven "
                f"(boot: {relation}) — manifest left unchanged"
            )
        return ""
    if relation == rp.BOOT_UNKNOWN:
        return rp.boot_unknown_reason(data.get("boot_id"), boot)
    return ""


def mode_for(data: dict[str, Any], boot: str, force: bool) -> str | None:
    """``post_reboot`` / ``same_boot``, or ``None`` when this manifest is not ours (yet):
    refused by :func:`mode_error`, or its park is not finished."""
    if mode_error(data, boot, force):
        return None
    if force or rp.compare_boots(data.get("boot_id"), boot) == rp.BOOT_OTHER:
        return MODE_POST_REBOOT
    if data.get("phase") == "parked":
        return MODE_SAME_BOOT
    return None  # the park of this boot is still running (or was interrupted): B3's -g


def _json_doc(text: str) -> dict[str, Any]:
    return rp._json_doc(text)  # pylint: disable=protected-access


def _tail(text: str) -> str:
    return rp._tail(text)  # pylint: disable=protected-access


# --------------------------------------------------------------------------- #
# The state machine
# --------------------------------------------------------------------------- #
class Resumer:  # pylint: disable=too-many-public-methods,too-many-instance-attributes  # one method per state step
    """Drives one manifest's entries; every state change is saved before the next action."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        deps: ResumeDeps,
        bridge: BridgeDeps,
        path: Path,
        data: dict[str, Any],
        mode: str,
        *,
        backend: str = BACKEND_ITERM,
    ):
        self.deps = deps
        #: The tick's GUI backend (resolved once by :func:`resume`): every child launch's ``-V``.
        self.backend = backend
        self.bridge = bridge
        self.path = path
        self.data = data
        self.mode = mode
        self.root = path.parent
        self.gen = str(data["generation"])
        self.legacy = int(data.get("version") or rp.VERSION) < 2
        self._live: set[str] = set()
        #: The tick's shared deadline (monotonic), set by :meth:`begin`.
        self.until = float("inf")
        #: False while :meth:`settle` runs: no tab opens, whatever time is left.
        self.opens = True

    # -- persistence ------------------------------------------------------- #
    def _stamp(self) -> str:
        return self.deps.now().isoformat(timespec="seconds")

    def save(self) -> None:
        self.data["updated_at"] = self._stamp()
        rp.write_manifest(self.path, self.data)

    @staticmethod
    def rec(entry: dict[str, Any]) -> dict[str, Any]:
        rec = entry.setdefault("resume", {})
        rec.setdefault("state", RS_PENDING)
        return rec

    def set_state(self, entry: dict[str, Any], state: str, reason: str = "") -> None:
        rec = self.rec(entry)
        rec["state"] = state
        rec["reason"] = reason
        rec["since"] = self._stamp()
        rec.setdefault("history", []).append({"state": state, "at": rec["since"], "reason": reason})
        self.save()
        if state in RELEASING:  # after the outcome is durable (tp#3247 B5i)
            self._release_reservations(entry)

    def block(self, entry: dict[str, Any], reason: str) -> None:
        self._abort_unlaunched(entry, f"blocked: {reason}")
        self.set_state(entry, RS_BLOCKED, reason)

    def note(self, entry: dict[str, Any], reason: str) -> None:
        rec = self.rec(entry)
        if rec.get("reason") != reason:
            rec["reason"] = reason
            self.save()

    # -- facts ------------------------------------------------------------- #
    def refresh_live(self) -> None:
        self._live = {
            live.session_id for live in self.bridge.discover() if live.alive and live.session_id
        }

    def source_live(self, entry: dict[str, Any]) -> bool:
        return str(entry["session_id"]) in self._live

    def _pid(self, entry: dict[str, Any]) -> int:
        try:
            return int(entry.get("pid") or 0)
        except (TypeError, ValueError):
            return 0

    def _ack_start(self, entry: dict[str, Any]) -> str:
        ack = entry.get("ack") or {}
        return str(ack.get("process_start") or "") if isinstance(ack, dict) else ""

    def exit_evidence(self, entry: dict[str, Any]) -> str:
        """Positive evidence the source process is gone (``""``: none). Never when its
        UUID is live in the registry."""
        if self.source_live(entry):
            return ""
        if self.mode == MODE_POST_REBOOT:
            return f"boot changed (manifest boot {self.data.get('boot_id')})"
        pid = self._pid(entry)
        if pid <= 0:
            return ""
        if not self.deps.pid_alive(pid):
            return f"pid {pid} gone"
        start, now_start = self._ack_start(entry), self.deps.pid_start(pid)
        if start and now_start and now_start != start:
            return f"pid {pid} is another process now"
        return ""

    def transfers(self, entry: dict[str, Any]) -> list[str]:
        """Every transfer of *entry* the park or this resume prepared."""
        rec = self.rec(entry)
        found = [
            str(entry.get("transfer_id") or "") if not entry.get("transfer_revoked") else "",
            str(entry.get("salvage_transfer") or ""),
            str(rec.get("transfer") or ""),
        ]
        return list(dict.fromkeys(t for t in found if t))

    # -- tp's reboot reservation (tp#3247 B5i) ------------------------------ #
    def _all_transfers(self, entry: dict[str, Any]) -> list[str]:
        """Every transfer the entry ever named, revoked clean ones included."""
        rec = self.rec(entry)
        found = [entry.get("transfer_id"), entry.get("salvage_transfer"), rec.get("transfer")]
        return list(dict.fromkeys(str(t) for t in found if t))

    def _release_reservations(self, entry: dict[str, Any]) -> None:
        """Enqueue the release of every managed reservation of *entry* (never raises)."""
        done = self.rec(entry).setdefault("reservation_release", {})
        for tid in self._all_transfers(entry):
            try:
                info = self.deps.transfer(tid)
                state = str(info.get("state") or "") if info is not None else ""
                got = self.deps.reservations.enqueue_terminal(tid, state)
            except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                got = f"error: {type(exc).__name__}: {exc}"[:200]
            if got:
                done[tid] = got
        self.save()

    def _protect(self, entry: dict[str, Any], tid: str) -> bool:
        """*tid* holds a confirmed reservation, or one is taken now (``late``); False =
        unavailable, the entry waits (the two-hour incident bounds it)."""
        info = self.deps.transfer(tid)
        if info is None or info.get("state") == "failed":
            return True  # _authorize / _reconcile judge it
        claimed = info.get("target_row") == "claimed" or int(info.get("target_launched_at") or 0)
        if claimed or info.get("state") in ("accepted", "finalized"):
            return True  # the successor's accept hook moves the claims: no new reserve
        res = self.deps.reservations
        rec = self.rec(entry)
        try:
            if res.confirmed(tid) is not None:
                return True
            outcome = res.reserve(
                transfer=tid,
                source=str(entry["session_id"]),
                target=str(info.get("target_session") or ""),
                generation=self.gen,
                role=str(rec.get("kind") or "clean"),
                late=True,
            )
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            self.note(entry, f"protection_pending: {type(exc).__name__}: {exc}"[:300])
            return False
        rec["reservation"] = {
            "transfer": tid,
            **outcome.to_dict(),
            **({"state": "late"} if outcome.ok else {}),
        }
        self.save()
        if not outcome.ok:
            self.note(entry, f"protection_pending: {outcome.error}"[:300])
            return False
        if entry.pop("reservation_missing", None):
            self.save()
        return True

    def _lost_prepare(self, entry: dict[str, Any], key: str) -> dict[str, Any] | None:
        """The transfer a lost ``start`` reply stored under *key* (source and generation
        validated), or ``None``."""
        try:
            doc = self.deps.reservations.lookup_key(key)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return None
        if doc is None or doc.get("source_session") != entry["session_id"]:
            return None
        return doc if doc.get("park_generation") == self.gen else None

    # -- aborts ------------------------------------------------------------ #
    def _abort(self, entry: dict[str, Any], tid: str, why: str) -> bool:
        """``continue-session abort`` *tid*: True once it is failed (or never existed)."""
        aborted = self.rec(entry).setdefault("aborted", {})
        if aborted.get(tid) is True:
            return True
        code, out, err = self.deps.ccc(
            ["abort", tid, "-r", f"reboot-resume {self.gen}: {why}"[:200], "-j"]
        )
        info = self.deps.transfer(tid)
        done = info is None or info.get("state") == "failed"
        aborted[tid] = (
            True if done else (_tail(err) or _json_doc(out).get("message") or f"exit {code}")
        )
        self.save()
        return done

    def _abort_unlaunched(self, entry: dict[str, Any], why: str) -> bool:
        """Abort every transfer of *entry* not launched yet; True when all are failed."""
        ok = True
        for tid in self.transfers(entry):
            info = self.deps.transfer(tid)
            if info is None or info.get("state") in ("failed", "accepted", "finalized"):
                continue
            ok = self._abort(entry, tid, why) and ok
        return ok

    # -- steps ------------------------------------------------------------- #
    def step(self, entry: dict[str, Any]) -> None:
        """Advance *entry* as far as it can go in this pass."""
        if self.rec(entry)["state"] == RS_OFFER_INTENT:  # bounded by its attempts, not by time
            self._offer_again(entry)
        elif self._overdue(entry):
            return
        if self.rec(entry)["state"] == RS_PENDING:
            self._start(entry)
        if self.rec(entry)["state"] in (RS_LAUNCH_INTENT, RS_LAUNCHED):
            self._reconcile(entry, launched_now=False)

    def _late(self) -> bool:
        """:data:`INCIDENT_AFTER` has passed since the generation's first attempt."""
        first = (self.data.get("resume") or {}).get("first_attempt_at")
        try:
            since = datetime.fromisoformat(str(first)) if first else None
        except ValueError:
            since = None
        return since is not None and self.deps.now() - since >= INCIDENT_AFTER

    def _overdue(self, entry: dict[str, Any]) -> bool:
        """The time limit: an entry unresolved :data:`INCIDENT_AFTER` after the first attempt
        is an incident, unless its handoff waits or its launch goes on. True = this step is
        done."""
        if not self._late():
            return False
        if self._keep_late(entry):
            return True
        rec = self.rec(entry)
        last = f"{rec['state']}: {rec.get('reason') or '-'}"
        self.incident(entry, f"unresolved 2 h after the first recovery attempt ({last})")
        return True

    def _keep_late(self, entry: dict[str, Any]) -> bool:
        """What the time limit never throws away: an ``authorized`` handoff is offered, a
        launch nobody claimed first goes back to it, one claimed less than
        :data:`INCIDENT_AFTER` ago (the user typed the line meanwhile) is followed."""
        rec = self.rec(entry)
        tid = str(rec.get("transfer") or "")
        info = self.deps.transfer(tid) if tid else None
        state = str(info.get("state") or "") if info is not None else ""
        if info is None or (self.deps.start_successors and state != "authorized"):
            return False
        launched = int(info.get("target_launched_at") or 0)
        claimed = launched > 0 or info.get("target_row") == "claimed"
        if state in ("prepared", "opened") and not claimed:
            got = self.deps.wait_again(tid)
            if got == PUT_LATER:
                self.note(entry, f"launch_unconfirmed: transfer {state}, just launched")
                return True
            if got != PUT_BACK:
                return False
            state = "authorized"
        if state == "authorized":
            self._offer_untabbed(entry)
            return True
        if state not in _UNDER_WAY:
            return False
        if rec["state"] not in (RS_LAUNCH_INTENT, RS_LAUNCHED):
            self.set_state(entry, RS_LAUNCH_INTENT, "found under way")
        self._reconcile(entry, launched_now=False)
        since = max(launched, int(info.get("launch_at") or 0)) / 1000
        recent = self.deps.now().timestamp() - since < INCIDENT_AFTER.total_seconds()
        return rec["state"] in RESOLVED or recent

    def incident(self, entry: dict[str, Any], reason: str) -> None:
        """Terminal: every transfer of *entry* aborted (best effort, the result kept as
        evidence), never replayed."""
        for tid in self.transfers(entry):
            info = self.deps.transfer(tid)
            if info is not None and info.get("state") not in ("failed", "finalized"):
                self._abort(entry, tid, f"incident: {reason}")
        self.set_state(entry, RS_INCIDENT, reason)

    def _settled(self, entry: dict[str, Any]) -> bool:
        """An entry with nothing to launch: headless (its executor's checkpoint) or
        ``idle_skipped`` without ``reopen_idle`` or without a restart (not running at the
        park: never relaunched, live or not; tp#3247 A3). True once its outcome is recorded."""
        if entry.get("headless"):
            self.set_state(entry, RS_HEADLESS, "settled by its executor checkpoint")
            return True
        if entry.get("state") == rp.ST_IDLE_SKIPPED:
            self.set_state(entry, RS_IDLE, "idle at the park: not relaunched")
            return True
        return False

    def _start(self, entry: dict[str, Any]) -> None:
        if self._settled(entry):
            return
        if self.source_live(entry):
            self._source_running(entry)
            return
        waiting = "" if self.deps.start_successors else self._authorized(entry)
        if waiting:  # by an earlier run: never planned, blocked or aborted again
            if self._protect(entry, waiting):
                self._offer(entry, waiting)
            return
        if self.legacy:
            plan = self._legacy_plan(entry)
        else:
            plan = self._plan(entry)
        if plan is None:
            return
        kind, tid, receipt = plan
        rec = self.rec(entry)
        rec.update(kind=kind, transfer=tid)
        self.save()
        if not self._protect(entry, tid):
            return
        problem = self._authorize(entry, tid, receipt)
        if problem:
            self.block(entry, problem)
        elif problem is not None:
            self._go_on(entry, tid)

    def _go_on(self, entry: dict[str, Any], tid: str) -> None:
        """The authorized handoff *tid*: offered to the user, or its successor launched."""
        if self.deps.start_successors:
            self._launch(entry, tid)
        else:
            self._offer(entry, tid)

    def _authorized(self, entry: dict[str, Any]) -> str:
        """The entry's chosen transfer while it is ``authorized`` (``""``: it is not)."""
        tid = str(self.rec(entry).get("transfer") or "")
        info = self.deps.transfer(tid) if tid else None
        return tid if info is not None and info.get("state") == "authorized" else ""

    # -- the offer --------------------------------------------------------- #
    def _offer(self, entry: dict[str, Any], tid: str) -> None:
        """One tab with *tid*'s start line, nothing started: the intent saved before the
        call, its answer after it. Only a recorded refusal is tried again, up to
        :data:`MAX_LAUNCH_ATTEMPTS`; an attempt without an answer (a crash) gets one more."""
        rec = self.rec(entry)
        if not self.opens:
            if rec["state"] == RS_PENDING:
                self.note(entry, "authorized: its tab waits for the terminal")
            return
        offer = rec.setdefault("offer", {"calls": 0, "lost": 0, "answer": "none"})
        if offer["answer"] == "intent":
            offer["lost"] += 1
            offer["answer"] = "lost"
            self.save()
        if offer["lost"] > 1:
            self.set_state(entry, RS_OFFERED, OFFER_UNSURE)
            return
        if self.until - self.deps.monotonic() < OPEN_WAIT_SEC:
            self.note(entry, "tick budget spent: the next tick opens it")
            return
        offer["calls"] += 1
        offer["answer"] = "intent"
        self.set_state(entry, RS_OFFER_INTENT, "")
        outcome = self.deps.show_line(str(entry.get("cwd") or ""), tid, self.backend)
        tab, why = self._tab(outcome)
        # The answer and what follows from it are one write: no crash falls in between.
        if tab is not None:
            offer.update(answer="opened", tab=tab)
            self.set_state(entry, RS_OFFERED, OFFER_UNSURE if tab["uncertain"] else "")
            return
        offer.update(answer="refused", why=why)
        if offer["lost"]:
            self.set_state(entry, RS_OFFERED, OFFER_UNSURE)
        elif offer["calls"] >= MAX_LAUNCH_ATTEMPTS:
            self.set_state(entry, RS_OFFERED, OFFER_NO_TAB)
        else:
            self.set_state(entry, RS_OFFER_INTENT, f"{OFFER_NO_TAB}: {why or '-'}")

    def _offer_untabbed(self, entry: dict[str, Any]) -> None:
        """Offered without a further tab: the notification carries the line."""
        offer = self.rec(entry).get("offer") or {}
        if self.source_live(entry):
            reason = OFFER_OLD_OPEN
        elif offer.get("lost") or offer.get("answer") == "intent":
            reason = OFFER_UNSURE
        else:
            reason = OFFER_NO_TAB
        self.set_state(entry, RS_OFFERED, reason)

    def _end_late_offers(self) -> None:
        """After this tick's attempts: an offer past the time limit gets no further one (a
        terminal that is never ready would keep the generation, and its hold, for ever)."""
        if self.deps.start_successors or not self._late():
            return
        for entry in self.pending():
            if self.rec(entry)["state"] == RS_OFFER_INTENT:
                self._offer_untabbed(entry)

    def _offer_again(self, entry: dict[str, Any]) -> None:
        """The next attempt of an offer, after reading what became of its handoff."""
        tid = str(self.rec(entry).get("transfer") or "")
        info = self.deps.transfer(tid) if tid else None
        state = str(info.get("state") or "") if info is not None else ""
        if state in _UNDER_WAY:  # the user typed the line meanwhile
            self.set_state(entry, RS_LAUNCH_INTENT, "found under way")
        elif self.source_live(entry):
            self._source_running(entry)
        elif info is None:
            self.block(entry, f"no such transfer {tid or '?'}")
        elif state == "failed":  # given up by the user or by the old session's next turn
            self.block(entry, f"transfer {tid} failed: {info.get('failure') or '-'}")
        else:
            self._go_on(entry, tid)

    def _tab(self, outcome: str) -> tuple[dict[str, Any] | None, str]:
        """The launcher's answer: the tab it opened or may have opened, else ``None`` and
        why nothing opened."""
        from . import terminal

        why = terminal.launch_reason(outcome)
        if not outcome and (self.backend != BACKEND_ITERM or why):
            return None, why
        # iTerm's empty answer can hide a slow Apple event: never proof of no tab
        return {
            "launcher": str(outcome),
            "uncertain": not outcome or terminal.launch_uncertain(outcome),
            "terminal_id": str(getattr(outcome, "terminal_id", "") or ""),
        }, ""

    def _source_running(self, entry: dict[str, Any]) -> None:
        """The old UUID is live: post-reboot ``live_found`` (Q1), same boot
        ``left_running`` — its transfers aborted FIRST, no successor, no kill.

        Without ``start_successors`` a handoff authorized before that is kept: opening the
        old session changes nothing, only its next completed turn ends the handoff."""
        if not self.deps.start_successors:
            if self._authorized(entry):
                self.set_state(entry, RS_OFFERED, OFFER_OLD_OPEN)
                return
            info = self.deps.transfer(str(self.rec(entry).get("transfer") or ""))
            if info is not None and info.get("state") in _UNDER_WAY:
                self.set_state(entry, RS_LAUNCH_INTENT, "found under way")
                return
        state = RS_LIVE_FOUND if self.mode == MODE_POST_REBOOT else RS_LEFT_RUNNING
        why = (
            "old session live after the restart"
            if state == RS_LIVE_FOUND
            else "still running (no restart)"
        )
        if not self._abort_unlaunched(entry, why):
            self.note(entry, f"abort_pending: {why}")
            return
        self.set_state(entry, state, why)

    def _plan(  # pylint: disable=too-many-return-statements  # one per park outcome
        self, entry: dict[str, Any]
    ) -> tuple[str, str, dict[str, Any]] | None:
        """A v2 entry → ``(kind, transfer, receipt)``; ``None`` after blocking/settling it."""
        state = str(entry.get("state") or "")
        if state == rp.ST_REFUSED:
            self.block(entry, f"refused by the park: {entry.get('reason') or '-'}")
            return None
        receipt = entry.get("exit_receipt")
        tid = str(entry.get("transfer_id") or "")
        if isinstance(receipt, dict) and tid and not entry.get("transfer_revoked"):
            return KIND_CLEAN, tid, receipt
        salvage = str(entry.get("salvage_transfer") or "")
        if state == rp.ST_SALVAGE_PENDING_RESUME:
            unconfirmed = entry.get(rp.EXIT_UNCONFIRMED)
            if isinstance(unconfirmed, dict) and tid and not entry.get("transfer_revoked"):
                return self._unconfirmed_plan(entry, tid, unconfirmed)
        if state == rp.ST_SALVAGE_DEFERRED and salvage:
            evidence = self.exit_evidence(entry)
            if not evidence:
                if self.mode == MODE_SAME_BOOT:
                    self._source_running(entry)  # alive, never confirmed gone
                else:
                    self.note(entry, "waiting: source exit not confirmed")
                return None
            return (
                KIND_DEGRADED,
                salvage,
                self._evidence_receipt(entry, entry.get("salvage_digest"), evidence),
            )
        if not tid and entry.get("prep_key") and not self.rec(entry).get("transfer"):
            lost = self._lost_prepare(entry, str(entry["prep_key"]))
            if lost is not None:  # recorded, so the outcome below aborts and releases it
                self.rec(entry)["transfer"] = str(lost["transfer"])
                self.save()
        if self.mode == MODE_SAME_BOOT and not self.exit_evidence(entry):
            self._source_running(entry)
            return None
        why = entry.get("salvage_error") or entry.get("hard_reason") or entry.get("reason") or "-"
        self.block(entry, f"no launchable transfer (park state {state or '?'}: {why})")
        return None

    def _unconfirmed_plan(
        self, entry: dict[str, Any], tid: str, unconfirmed: dict[str, Any]
    ) -> tuple[str, str, dict[str, Any]] | None:
        """tp#3247 B10b: the clean handoff only after a boot change with the transcript
        stamp still the acknowledgment's, else the salvage — the clean transfer aborted
        first, then the salvage prepared under the park's key. ``None`` = waiting, or settled
        (running, incident)."""
        evidence = self.exit_evidence(entry)
        if not evidence:
            if self.mode == MODE_SAME_BOOT:
                self._source_running(entry)  # the old UUID stays, no successor
            else:
                self.note(entry, "waiting: source exit not confirmed")
            return None
        rec = self.rec(entry)
        choice = rec.get("exit_unconfirmed_choice")
        if not isinstance(choice, dict) or choice.get("kind") not in (KIND_CLEAN, KIND_DEGRADED):
            want = [int(x) for x in unconfirmed.get("transcript_stamp") or []]
            stamp = rp.transcript_stamp(self.bridge, entry)
            if self.mode != MODE_POST_REBOOT:
                kind, why = KIND_DEGRADED, "no restart: the clean handoff needs a boot change"
            elif stamp is None:
                kind, why = KIND_DEGRADED, "transcript unreadable: the stamp is unproven"
            elif stamp != want:
                kind, why = KIND_DEGRADED, "transcript changed after the acknowledgment"
            else:
                kind, why = KIND_CLEAN, "boot changed, transcript unchanged since the ack"
            choice = {"kind": kind, "reason": why, "at": self._stamp()}
            rec["exit_unconfirmed_choice"] = choice
            self.save()  # durable BEFORE any abort: the choice never flips
        if choice["kind"] == KIND_CLEAN:
            proof = f"{evidence}; {choice['reason']}"
            return (
                KIND_CLEAN,
                tid,
                self._evidence_receipt(entry, entry.get("payload_digest"), proof),
            )
        if not self._abort(entry, tid, f"exit unconfirmed: salvage instead ({choice['reason']})"):
            self.note(entry, f"abort_pending: {tid}")
            return None
        salvage = self._salvage_prepare(entry)
        if not salvage:
            return None
        return (
            KIND_DEGRADED,
            salvage,
            self._evidence_receipt(entry, entry.get("salvage_digest"), evidence),
        )

    def _salvage_prepare(self, entry: dict[str, Any]) -> str:
        """The salvage transfer of a ``salvage_pending_resume`` entry, prepared now under the
        park's ``salvage_key`` (a lost reply recovered by that key); ``""`` after recording
        the failure as an ``incident``."""
        have = str(entry.get("salvage_transfer") or "")
        if have:
            return have
        sid, key = str(entry["session_id"]), str(entry.get("salvage_key") or "")
        if not key:
            self.incident(entry, "salvage prepare at resume: the park recorded no salvage key")
            return ""
        doc = self._lost_prepare(entry, key)
        if doc is None or doc.get("state") not in ("deferred", "authorized"):
            label = str(entry.get("account") or "")
            if not label:
                label, problem = self.deps.account_label(str(entry.get("config_dir") or ""))
                if not label:
                    self.incident(entry, f"salvage prepare at resume: account: {problem}")
                    return ""
            argv = ["start", "-s", sid, "-A", label, "-L", "-F", "-H", "-K", key, "-j"]
            code, out, err = self.deps.ccc(argv)
            doc = _json_doc(out)
            if not (code == 0 and doc.get("transfer") and doc.get("state") == "deferred"):
                why = _tail(err) or str(doc.get("failure") or doc.get("error") or f"exit {code}")
                self.incident(entry, f"salvage prepare at resume failed: {why}")
                return ""
        entry.update(
            salvage_transfer=str(doc["transfer"]),
            salvage_target=str(doc.get("target_session") or ""),
            salvage_digest=str(doc.get("prompt_sha256") or ""),
            salvage_prepared_at=self._stamp(),
        )
        self.save()
        return str(doc["transfer"])

    def _legacy_plan(self, entry: dict[str, Any]) -> tuple[str, str, dict[str, Any]] | None:
        """A rev-5 (B3) entry: a handoff transfer prepared only with source-exit evidence."""
        rec = self.rec(entry)
        state = str(entry.get("state") or "")
        if state in LEGACY_EXITED:
            evidence = f"B3 {state}: pid {self._pid(entry)} revalidated before its SIGTERM"
        elif self.mode == MODE_POST_REBOOT and not self.source_live(entry):
            evidence = f"pid {self._pid(entry)} gone: boot changed"
        elif self.mode == MODE_SAME_BOOT:
            if self.exit_evidence(entry):
                self.block(entry, f"legacy entry {state}: gone without a revalidated exit")
            else:
                self._source_running(entry)
            return None
        else:
            self.block(entry, f"legacy entry {state}: no source-exit evidence")
            return None
        if self._pid(entry) <= 0:
            self.block(entry, "legacy entry without a pid: no exit evidence")
            return None
        handoff = rp.handoff_path(self.root, self.gen, str(entry["session_id"]))
        if not rp.handoff_ok(handoff, self.gen):
            self.block(entry, "legacy entry without a valid handoff")
            return None
        if not rec.get("transfer") and not self._legacy_prepare(entry, handoff):
            return None
        tid, digest = str(rec["transfer"]), str(rec.get("payload_digest") or "")
        return KIND_LEGACY, tid, self._evidence_receipt(entry, digest, evidence)

    def _legacy_prepare(self, entry: dict[str, Any], handoff: Path) -> bool:
        """``continue-session start -L -G``: the B3 handoff as a deferred transfer."""
        sid = str(entry["session_id"])
        rec = self.rec(entry)
        label, problem = self.deps.account_label(str(entry.get("config_dir") or ""))
        if not label:
            self.block(entry, f"account: {problem}")
            return False
        if not rec.get("prep_key"):
            rec["prep_key"] = f"{self.gen}:{sid}"
            self.save()  # durable BEFORE the call: a retry repeats the same key
        lost = self._lost_prepare(entry, str(rec["prep_key"]))
        if lost is not None and lost.get("state") in ("deferred", "authorized"):
            rec.update(
                transfer=str(lost["transfer"]),
                target=str(lost.get("target_session") or ""),
                payload_digest=str(lost.get("prompt_sha256") or ""),
                prepare_recovered=True,
            )
            self.save()
            return True
        argv = ["start", "-s", sid, "-A", label, "-L", "-G", "-K", str(rec["prep_key"])]
        argv += ["-f", str(handoff), "-j"]
        code, out, err = self.deps.ccc(argv)
        doc = _json_doc(out)
        if code == 0 and doc.get("transfer") and doc.get("state") == "deferred":
            rec.update(
                transfer=str(doc["transfer"]),
                target=str(doc.get("target_session") or ""),
                payload_digest=str(doc.get("prompt_sha256") or ""),
            )
            self.save()
            return True
        why = _tail(err) or str(doc.get("failure") or doc.get("error") or f"exit {code}")
        self.block(entry, f"prepare: {why}")
        return False

    def _evidence_receipt(
        self, entry: dict[str, Any], digest: Any, evidence: str
    ) -> dict[str, Any]:
        """The exit receipt of a degraded or legacy source: positive exit evidence, not a
        clean park (the receipt keys :data:`transfer_store.RECEIPT_KEYS` plus why)."""
        return {
            "generation": self.gen,
            "source_session": str(entry["session_id"]),
            "pid": self._pid(entry),
            "process_start": self._ack_start(entry) or f"boot:{self.data.get('boot_id') or '?'}",
            "payload_digest": str(digest or ""),
            "evidence": evidence,
        }

    def _authorize(self, entry: dict[str, Any], tid: str, receipt: dict[str, Any]) -> str | None:
        """``""`` = launchable now, else why it is blocked; ``None`` = already under way
        (reconciled instead) or waiting."""
        info = self.deps.transfer(tid)
        if info is None:
            return f"no such transfer {tid}"
        state = str(info.get("state") or "")
        if state == "failed":
            return f"transfer {tid} failed: {info.get('failure') or '-'}"
        if state in _UNDER_WAY:  # launched by an earlier run that lost its record
            self.set_state(entry, RS_LAUNCH_INTENT, "found under way")
            return None
        if state == "deferred":
            problem = self.deps.authorize(tid, self.gen, receipt)
            if problem:
                return f"authorize: {problem}"
            self.rec(entry)["authorized_at"] = self._stamp()
            self.save()
        return ""

    def _launch(self, entry: dict[str, Any], tid: str) -> None:
        """``launch_intent`` durably, THEN ``continue-session launch -V <backend> -y``, then
        reconcile. ``-y``: only a run the user typed gets here (:meth:`_go_on`).

        The call only OPENS the target (at most :data:`OPEN_WAIT_SEC`, clamped to the tick's
        budget); its accept is reconciled by later passes. Under :data:`MIN_OPEN_SEC` left,
        nothing starts: the entry stays where it is for the next tick."""
        wait = int(min(float(OPEN_WAIT_SEC), self.until - self.deps.monotonic()))
        if wait < MIN_OPEN_SEC:
            self.note(entry, "tick budget spent: the next tick opens it")
            return
        rec = self.rec(entry)
        rec["launch_calls"] = int(rec.get("launch_calls") or 0) + 1
        self.set_state(entry, RS_LAUNCH_INTENT, "")
        argv = ["launch", tid, "-w", str(wait), "-V", self.backend, "-y", "-j"]
        code, out, err = self.deps.ccc(argv)
        rec["last_launch"] = {
            "code": code,
            "message": _tail(err) or _tail(out),
            "at": self._stamp(),
        }
        self.save()
        self._reconcile(entry, launched_now=True)

    def _reconcile(  # pylint: disable=too-many-return-statements,too-many-branches  # one per transfer state
        self, entry: dict[str, Any], *, launched_now: bool
    ) -> None:
        """Advance a launch from the transfer store alone: never a second tab or prompt."""
        rec = self.rec(entry)
        tid = str(rec.get("transfer") or "")
        info = self.deps.transfer(tid) if tid else None
        if info is None:
            self.incident(entry, f"transfer {tid or '?'} vanished after the launch intent")
            return
        state = str(info.get("state") or "")
        rec["target"] = str(info.get("target_session") or rec.get("target") or "")
        if state == "failed":
            self.incident(entry, f"transfer {tid} failed: {info.get('failure') or '-'}")
            return
        if state in ("accepted", "finalized"):
            if rec["state"] != RS_LAUNCHED:  # an accept proves the draft was claimed
                self.set_state(entry, RS_LAUNCHED, "")
            if state == "accepted" and not launched_now:
                self.deps.ccc(["launch", tid, "-w", "0", "-j"])  # finalizes, opens nothing
            if info.get("first_turn_seen"):
                self.set_state(entry, RS_ACCEPTED, "")
            else:
                self.note(entry, "accepted, first prompt not seen yet")
            return
        if int(info.get("target_launched_at") or 0) > 0 or info.get("target_row") == "claimed":
            if rec["state"] != RS_LAUNCHED:
                self.set_state(entry, RS_LAUNCHED, "")
            self.note(entry, "waiting for accept")
            return
        if rec["state"] == RS_LAUNCHED:
            self.note(entry, "waiting for accept")
            return
        unclaimed = state == "authorized" or (
            state == "prepared" and info.get("target_row") == "none"
        )
        if not unclaimed:
            self.note(entry, f"launch_unconfirmed: transfer {state}, target draft not claimed")
            return
        message = str((rec.get("last_launch") or {}).get("message") or "")
        if launched_now:
            if any(m in message for m in _FATAL_LAUNCH):
                self.block(entry, f"launch refused: {message}")
            elif int(rec.get("launch_calls") or 0) >= MAX_LAUNCH_ATTEMPTS:
                if state == "authorized":
                    self._offer_untabbed(entry)  # nothing opened: the handoff waits
                else:
                    self.block(
                        entry, f"launch refused {MAX_LAUNCH_ATTEMPTS} times: {message or '-'}"
                    )
            else:
                self.note(entry, f"launch not under way: {message or '-'}")
            return
        if state == "prepared" and not self.deps.start_successors:
            if self.deps.wait_again(tid) != PUT_BACK:  # just launched, or claimed since
                self.note(entry, "launch_unconfirmed: transfer prepared, no target row yet")
                return
            state = "authorized"  # a waiting ``prepared`` one would be failed by a sweep
        if state == "authorized" and self.source_live(entry):
            self._source_running(entry)
            return
        calls = int(rec.get("launch_calls") or 0)
        if self.deps.start_successors and state == "authorized" and calls >= MAX_LAUNCH_ATTEMPTS:
            # Put back by ``wait_again`` after each launch: never one more tab per grace.
            self.note(entry, f"no tab started it in {calls} launches: waits for its start line")
            return
        if not self._protect(entry, tid):
            return
        self._go_on(entry, tid)  # proven unclaimed: nothing can have opened

    # -- idle sessions (``reopen_idle``) ------------------------------------ #
    def _idle_open(  # pylint: disable=too-many-return-statements  # one per outcome
        self, entry: dict[str, Any]
    ) -> None:
        """Settle a pending idle entry, or open its one tab (the intent saved first)."""
        if self._overdue(entry):
            return
        sid, rec = str(entry["session_id"]), self.rec(entry)
        missing = entry.get(rp.CONVERSATION_MISSING)
        if missing:
            self.block(entry, f"its conversation is missing: {missing}")
            return
        settled = self._closed_since(entry)
        if settled:
            self.set_state(entry, RS_IDLE, settled)
            return
        if not self.opens:
            return
        if self.until - self.deps.monotonic() < OPEN_WAIT_SEC:
            self.note(entry, "tick budget spent: the next tick opens it")
            return
        try:  # fresh: the opens before this one took time
            self.refresh_live()
            live = self.source_live(entry) or bool(self.deps.session_processes(sid))
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            self.note(entry, f"waiting: cannot tell whether it is live ({type(exc).__name__})")
            return
        if live:
            self.set_state(entry, RS_IDLE, "already live: no second tab")
            return
        check = self.deps.reopen_check(entry)
        if check.refusal:
            self.block(entry, check.refusal)
            return
        rec["open_calls"] = int(rec.get("open_calls") or 0) + 1
        rec["intent_at"] = self.deps.now().timestamp()
        rec["cwd"] = check.cwd
        rec["open"] = None
        self.set_state(entry, RS_REOPEN_INTENT, "")
        self._opened(entry, self.deps.reopen(entry, self.backend, check.new_session))

    def _opened(self, entry: dict[str, Any], outcome: str) -> None:
        """Record what the launcher answered; only a proven non-open is tried again."""
        rec = self.rec(entry)
        tab, why = self._tab(outcome)
        if tab is not None:
            rec["open"] = tab
            self.save()
        elif rec["open_calls"] >= MAX_LAUNCH_ATTEMPTS:
            self.incident(
                entry, f"no terminal tab after {MAX_LAUNCH_ATTEMPTS} attempts: {why or '-'}"
            )
        else:
            self.set_state(entry, RS_PENDING, f"no tab opened: {why or '-'}")

    def _closed_since(self, entry: dict[str, Any]) -> str:
        """Why the session needs no tab any more: handed off or marked done after the park
        recorded it. A mark from before (its tab was still open) does not count."""
        try:
            since = datetime.fromisoformat(str(entry.get("idle_at"))).timestamp() * 1000
        except ValueError:
            return ""
        handed, done = self.deps.closed_at(str(entry["session_id"]))
        if handed > since:
            return "handed off since the park"
        return "marked done since the park" if done > since else ""

    def _idle_look(self, entry: dict[str, Any]) -> None:
        """Look for the reopened session; proven at the second look, never opened again."""
        rec = self.rec(entry)
        try:
            proc = self._reopened_process(entry)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            proc = None
            self.note(entry, f"reopen_unproven: {type(exc).__name__}: {exc}"[:300])
        else:
            if proc is None:
                self.note(entry, "reopen_unproven: no process of it on the opened tab")
        if proc is None:
            rec.pop("seen", None)
            self._overdue(entry)
            return
        now, seen = self.deps.now().timestamp(), rec.get("seen") or {}
        if (seen.get("pid"), seen.get("start")) != (proc.pid, proc.start):
            rec["seen"] = {"pid": proc.pid, "start": proc.start, "tty": proc.tty, "at": now}
            self.note(entry, "reopened, waiting for the second look")
            self.save()
        elif now - float(seen["at"]) >= REOPEN_SETTLE_SEC:
            self.set_state(entry, RS_REOPENED, "")

    def _reopened_process(self, entry: dict[str, Any]) -> SessionProcess | None:
        """The process that proves the reopening right now (module doc), or ``None``."""
        from . import accounts, bridge_inputs

        rec = self.rec(entry)
        terminal_id = str((rec.get("open") or {}).get("terminal_id") or "")
        # The id is resolved at every look: a tty is reused, a terminal id is not.
        tty = self.deps.terminal_tty(terminal_id) if terminal_id else ""
        if terminal_id and not tty:
            return None
        for proc in self.deps.session_processes(str(entry["session_id"])):
            started = bridge_inputs.parse_lstart(proc.start)
            if started is None or started < math.floor(float(rec["intent_at"])):
                continue
            # No id (iTerm, or a run that died before the answer): the tick's app hosts it.
            on_tab = proc.tty == tty if terminal_id else proc.backend == self.backend
            if (
                on_tab
                and not proc.conflict
                and accounts.same_config_dir(proc.config_dir, str(entry.get("config_dir") or ""))
                and os.path.realpath(proc.cwd) == os.path.realpath(str(rec.get("cwd") or ""))
            ):
                return proc
        return None

    # -- the run ----------------------------------------------------------- #
    def begin(self, until_mono: float) -> None:
        """Start the clock (the time limit counts from the first run) and save it."""
        self.until = until_mono
        meta = self.data.setdefault("resume", {})
        if meta.get("mode") != self.mode:
            meta.update({"mode": self.mode, "started_at": self._stamp()})
        meta.setdefault("first_attempt_at", self._stamp())
        self.save()

    def settle(self, until_mono: float) -> None:
        """Everything that needs no terminal, before it is asked: exit proof, reservation,
        authorization, the time limit, a launch under way. Opens nothing, starts nothing."""
        self.begin(until_mono)
        self.refresh_live()
        self.opens = False
        try:
            self._pass()
        finally:
            self.opens = True

    def without_terminal(self) -> None:
        """The end of a settled run whose terminal did not get ready: look for the idle tabs
        opened before, end what is past the time limit."""
        self.refresh_live()
        self._look()
        self._end_late_offers()
        if not self.pending():
            self.finish()

    def _look(self) -> None:
        for entry in self.pending():
            if (
                reopens(self.data, entry, self.mode)
                and self.rec(entry)["state"] == RS_REOPEN_INTENT
            ):
                self._idle_look(entry)

    def _pass(self) -> None:
        """One pass: handoff successors, then every idle tab, then the proofs."""
        idle = [e for e in self.pending() if reopens(self.data, e, self.mode)]
        for entry in self.pending():
            if not reopens(self.data, entry, self.mode):
                self.step(entry)
        for entry in idle:
            if self.rec(entry)["state"] == RS_PENDING:
                self._idle_open(entry)
        if self.opens:  # a look needs the tick's terminal app
            self._look()

    def pending(self) -> list[dict[str, Any]]:
        return [e for e in self.data["entries"] if self.rec(e)["state"] not in RESOLVED]

    def run(self, until_mono: float) -> None:
        self.begin(until_mono)
        while True:
            self.refresh_live()
            self._pass()
            left = until_mono - self.deps.monotonic()
            if not self.pending() or left <= 0:
                break
            self.deps.sleep(min(PASS_SEC, left))  # never past the tick's budget
        self._end_late_offers()
        if not self.pending():
            self.finish()

    def _release(self, meta: dict[str, Any], token: str) -> bool:
        """The hold release, retried on a transient failure; True once it is final."""
        if meta.get("hold_release"):
            return True
        for attempt in range(RELEASE_TRIES):
            result = self.deps.release(token)
            meta.setdefault("hold_attempts", []).append({"at": self._stamp(), "result": result})
            if release_terminal(result):
                meta["hold_release"] = result
                self.save()
                return True
            self.save()
            if attempt + 1 < RELEASE_TRIES:
                self.deps.sleep(RELEASE_RETRY_SEC)
        first = meta.get("first_attempt_at")
        try:
            overdue = (
                bool(first)
                and self.deps.now() - datetime.fromisoformat(str(first)) >= INCIDENT_AFTER
            )
        except ValueError:
            overdue = True
        if overdue:  # bounded: the generation finishes, the failure stays on record
            meta["hold_release"] = f"{_GAVE_UP}{meta['hold_attempts'][-1]['result']}"
            self.save()
            return True
        return False

    def finish(self) -> None:
        """Every entry resolved: release the hold, ONE notification, mark done.

        Each step is recorded before the next, and ``done`` comes last: a run interrupted
        in between finds the manifest still open with nothing pending and finishes only the
        missing steps (the hold is never released twice, the notification never resent:
        :meth:`_notify_once`). A transient release failure leaves the manifest open for the
        next run.
        """
        meta = self.data.setdefault("resume", {})
        token = self.data.get("hold_token")
        if token and not self._release(meta, str(token)):
            return
        if not token and self.data.get(HOLD_NOTE):
            meta["hold_release"] = str(self.data[HOLD_NOTE])  # never held: nothing to release
        self._recover_headless(meta)
        counts = outcome_counts(self.data)
        meta["counts"] = counts
        meta["verified"] = verified_counts(self.data)
        self._notify_once(meta, counts)
        self.data["phase"] = "done"
        meta["done_at"] = self._stamp()
        self.save()

    def _recover_headless(self, meta: dict[str, Any]) -> None:
        """An attended restart (``reopen_idle``): after the hold's release its headless work
        is named. Starts nothing, so a run after an interrupted one reads it afresh."""
        if not self.data.get(rp.REOPEN_IDLE) or not self.data.get("headless"):
            return
        try:
            owners, waiting = self._headless_owners()
            found = rh.recover(self.deps.headless, self.data, self.gen, owners, waiting)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            why = f"headless recovery failed: {type(exc).__name__}: {exc}"[:300]
            found = [{"kind": "ledger", "owner": "", "state": rh.REC_OPEN, "detail": why}]
        meta["headless"] = found
        self.save()

    def _headless_owners(self) -> tuple[dict[str, str], dict[str, str]]:
        """The *owners* and *waiting* of :func:`reboot_headless.recover`. An offered handoff
        is read again: a hold that was slow to release leaves time to type its line."""
        owners: dict[str, str] = {}
        waiting: dict[str, str] = {}
        for entry in self.data["entries"]:
            rec, sid = self.rec(entry), str(entry["session_id"])
            target = str(rec.get("target") or sid)
            accepted = rec["state"] == RS_ACCEPTED
            if rec["state"] == RS_OFFERED:
                tid = str(rec.get("transfer") or "")
                info = self.deps.transfer(tid) or {}
                accepted = info.get("state") in ("accepted", "finalized")
                target = str(info.get("target_session") or target)
                if info.get("state") == "failed":  # the old session went on, or given up
                    self.refresh_live()
                    if self.source_live(entry):
                        owners[sid] = sid
                elif not accepted:
                    waiting[sid] = tid
            if accepted:
                owners.update({sid: sid, target: sid})
            elif rec["state"] in (RS_LIVE_FOUND, RS_LEFT_RUNNING):
                owners[sid] = sid
        return owners, waiting

    def _notify_once(self, meta: dict[str, Any], counts: dict[str, int]) -> None:
        """The generation's ONE notification: its send intent saved BEFORE the send, the
        ``sent`` stamp after. An intent found without the stamp (a crash in between) or a
        send that raised is ``ambiguous``: recorded, never resent."""
        sent = meta.get("notify")
        if not isinstance(sent, dict) and meta.get("notified_at"):  # a pre-B11 manifest
            sent = {"state": "sent", "at": meta["notified_at"]}
            meta["notify"] = sent
        if isinstance(sent, dict):
            if sent.get("state") == "intent":
                sent.update(state="ambiguous", reason="intent without a sent stamp: not resent")
                self.save()
            return
        text = notification(self.data, self.mode, counts)
        intent = {"key": f"reboot-resume:{self.gen}", "state": "intent", "at": self._stamp()}
        meta["notify"] = intent
        self.save()
        try:
            self.deps.notify(text)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            intent.update(state="ambiguous", reason=f"send raised {type(exc).__name__}: not resent")
            self.save()
            return
        intent.update(state="sent")
        meta["notified_at"] = self._stamp()
        self.save()


COUNT_KEYS = (
    "clean",
    "degraded",
    "hard",
    "headless",
    "incident",
    "blocked",
    "idle",
    "reopened",
    "offered",
)


def outcome_counts(data: dict[str, Any]) -> dict[str, int]:
    """clean / degraded (accepted successors) / hard (old session left running or live
    again) / headless / incident / blocked / idle (not running at the park, not
    relaunched) / reopened (an idle session back in its own tab) / offered (a handoff that
    waits for its start line)."""
    counts = dict.fromkeys(COUNT_KEYS, 0)
    for entry in data.get("entries", []):
        rec = entry.get("resume") or {}
        state = rec.get("state")
        if state == RS_ACCEPTED:
            counts["degraded" if rec.get("kind") == KIND_DEGRADED else "clean"] += 1
        elif state in (RS_LEFT_RUNNING, RS_LIVE_FOUND):
            counts["hard"] += 1
        elif state == RS_HEADLESS:
            counts["headless"] += 1
        elif state == RS_INCIDENT:
            counts["incident"] += 1
        elif state == RS_BLOCKED:
            counts["blocked"] += 1
        elif state == RS_IDLE:
            counts["idle"] += 1
        elif state == RS_REOPENED:
            counts["reopened"] += 1
        elif state == RS_OFFERED:
            counts["offered"] += 1
    return counts


def verified_counts(data: dict[str, Any]) -> dict[str, int]:
    """The verified summary: interactive successors resumed (accepted AND first prompt
    seen: ``accepted``) of the entries that needed one, the offered ones apart, and headless
    executors whose checkpoint the ledger PROVED (``readout`` entries ``done``) of those it
    tracked."""
    entries = data.get("entries", [])
    interactive = [
        e for e in entries if not e.get("headless") and e.get("state") != rp.ST_IDLE_SKIPPED
    ]
    book: Any = data.get("headless")
    readout: Any = book.get("readout") if isinstance(book, dict) else None
    found: Any = readout.get("entries") if isinstance(readout, dict) else None
    ledger = [e for e in found or [] if isinstance(e, dict)]
    states = [(e.get("resume") or {}).get("state") for e in interactive]
    offered = states.count(RS_OFFERED)
    return {
        "interactive_resumed": states.count(RS_ACCEPTED),
        "interactive_total": len(interactive) - offered,
        "interactive_offered": offered,
        "headless_verified": sum(1 for e in ledger if e.get("done") is True),
        "headless_total": len(ledger) or sum(1 for e in entries if e.get("headless")),
    }


def notification(data: dict[str, Any], mode: str, counts: dict[str, int]) -> str:
    what = "after the macOS update restart" if mode == MODE_POST_REBOOT else "(no restart happened)"
    text = f"ccc reboot-resume {data.get('generation')} {what}: " + ", ".join(
        f"{counts[key]} {key}"
        for key in COUNT_KEYS
        if (key != "reopened" or data.get(rp.REOPEN_IDLE)) and (key != "offered" or counts[key])
    )
    lines = start_lines(data)
    if lines:
        text += f"; start by hand: {'; '.join(lines)}"
    ver = verified_counts(data)
    waiting = f"{ver['interactive_offered']} waiting for you, " if lines else ""
    text += (
        f"; verified: {ver['interactive_resumed']}/{ver['interactive_total']} interactive "
        f"resumed, {waiting}"
        f"{ver['headless_verified']}/{ver['headless_total']} headless checkpointed"
    )
    released = str((data.get("resume") or {}).get("hold_release") or "")
    if released.startswith(_GAVE_UP):
        text += f"; tp hold NOT released: {released.removeprefix(_GAVE_UP)}"
    live = [
        str(e.get("session_id"))[:8]
        for e in data.get("entries", [])
        if (e.get("resume") or {}).get("state") == RS_LIVE_FOUND
    ]
    if live:
        text += f"; old session(s) live again, left running, no successor: {', '.join(live)}"
    missing = [
        str(e.get("session_id"))[:8]
        for e in data.get("entries", [])
        if e.get("reservation_missing")
    ]
    if missing:
        text += f"; tp reboot reservation missing (degraded): {', '.join(missing)}"
    for entry in data.get("entries", []):
        rec = entry.get("resume") or {}
        if reopens(data, entry, mode) and rec.get("state") in (RS_BLOCKED, RS_INCIDENT):
            sid = entry.get("session_id")
            text += f"; not reopened: {sid} ({rec.get('reason')}): ccc resume-job {sid}"
    for line in headless_lines(data):
        text += f"; {line}"
    return text


def start_lines(data: dict[str, Any]) -> list[str]:
    """``<old session>: <start line>`` of every offered entry."""
    lines = []
    for entry in data.get("entries", []):
        rec = entry.get("resume") or {}
        if rec.get("state") == RS_OFFERED:
            line = start_line(str(rec.get("transfer") or ""), str(rec.get("reason") or ""))
            lines.append(f"{str(entry.get('session_id'))[:8]}: {line}")
    return lines


def start_line(transfer: str, reason: str) -> str:
    """The start line of one handoff offered for *reason*, with what has to happen first."""
    from .continue_session import start_command

    hint = " (close the old session first)" if reason == OFFER_OLD_OPEN else ""
    return f"{start_command(transfer)}{hint}"


def headless_lines(data: dict[str, Any]) -> list[str]:
    """One line per headless entry of an attended park: who owns it, what became of it."""
    lines = []
    for item in (data.get("resume") or {}).get("headless") or []:
        ident = item.get("worker") or item.get("launch") or item.get("pid") or "?"
        owner = f", owner {item['owner']}" if item.get("owner") else ""
        lines.append(f"headless {item['kind']} {ident}{owner}: {item['state']} ({item['detail']})")
    return lines


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def needs_terminal(data: dict[str, Any], mode: str | None) -> bool:
    """A post-reboot manifest with an unresolved entry that needs an interactive
    successor, or an idle session to reopen (a headless entry, an idle one without
    ``reopen_idle`` and one whose conversation is missing never do)."""
    if mode != MODE_POST_REBOOT:
        return False
    return any(
        (e.get("resume") or {}).get("state", RS_PENDING) not in RESOLVED
        and not e.get("headless")
        and (
            e.get("state") != rp.ST_IDLE_SKIPPED
            or (reopens(data, e, mode) and not e.get(rp.CONVERSATION_MISSING))
        )
        for e in data.get("entries", [])
    )


def _start_app(deps: ResumeDeps, root: Path, backend: str) -> None:
    """Start the absent *backend* app ONCE (:data:`START_ARGV`); a failure backs off
    (its own :data:`START_STATE` file, doubling from :data:`ITERM_BACKOFF_SEC`).
    :class:`NotReady` while backing off or after a failed start."""
    app = APP_NAME[backend]
    path = root / START_STATE[backend]
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    now = deps.now()
    try:
        retry_after = datetime.fromisoformat(str(state["retry_after"]))
    except (KeyError, ValueError):
        retry_after = None
    if retry_after is not None and now < retry_after:
        raise NotReady(
            f"{app} is not running; its start is backing off until {state['retry_after']} "
            f"({state.get('last_error') or '-'}) — the next tick retries"
        )
    error = deps.start_app(backend)
    state["last_attempt_at"] = now.isoformat(timespec="seconds")
    if error:
        failures = int(state.get("failures") or 0) + 1
        delay = min(ITERM_BACKOFF_MAX_SEC, ITERM_BACKOFF_SEC * 2 ** (failures - 1))
        state.update(
            failures=failures,
            last_error=error[:300],
            retry_after=(now + timedelta(seconds=delay)).isoformat(timespec="seconds"),
        )
        rp.write_manifest(path, state)
        raise NotReady(f"{app} is not running and could not be started ({error}) — backing off")
    state.update(failures=0, last_error="", started_at=state["last_attempt_at"])
    state.pop("retry_after", None)
    rp.write_manifest(path, state)


def _wait_for_app(deps: ResumeDeps, root: Path, deadline: float, backend: str) -> dict[str, Any]:
    """The *backend* app ready inside the tick's *deadline*: started once when absent, then
    the backend-only probe retried until a CONFIRMED tab (:data:`terminal.TAB_LAUNCHERS`,
    never an unconfirmed Ghostty one); ``{"launcher": …, "iterm_started": …,
    "ghostty_started": …}`` or :class:`NotReady`."""
    from . import terminal

    got: dict[str, Any] = {"iterm_started": False, "ghostty_started": False}
    if not deps.app_running(backend):
        _start_app(deps, root, backend)
        got[STARTED_FIELD[backend]] = True
    while True:
        launcher = deps.probe(backend)
        if launcher in terminal.TAB_LAUNCHERS and not terminal.launch_uncertain(launcher):
            got["launcher"] = str(launcher)
            return got
        left = deadline - deps.monotonic()
        if left <= 0:
            landed = launcher or "nowhere"
            if terminal.launch_uncertain(launcher):
                landed = f"{launcher}, unconfirmed"
            raise NotReady(
                f"{APP_NAME[backend]} cannot open a tab yet (probe landed {landed}) — "
                "the next tick retries"
            )
        deps.sleep(min(PROBE_RETRY_SEC, left))


def _terminal(
    deps: ResumeDeps, root: Path, until: float, runs: list[Resumer], result: dict[str, Any]
) -> str:
    """The tick's backend, resolved ONCE (the start, the probe and every child's ``-V``
    agree, even when the config changes mid-tick) and proven ready when an entry needs
    it; recorded in *result* and in *runs*. ``""``, or why nothing can open now."""
    try:
        backend = deps.backend()
        result["backend"] = backend
        for one in runs:
            one.backend = backend
        if any(needs_terminal(one.data, one.mode) for one in runs):
            if deps.monotonic() >= until:
                raise NotReady("no time left in this tick for the terminal")
            result.update(_wait_for_app(deps, root, until, backend))
    except NotReady as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return f"the terminal check failed: {type(exc).__name__}: {exc}"[:300]
    return ""


def _summary(path: Path, data: dict[str, Any], mode: str | None, error: str) -> dict[str, Any]:
    return {
        "generation": data.get("generation"),
        "manifest": str(path),
        "mode": mode,
        "error": error,
        "phase": data.get("phase"),
        "counts": outcome_counts(data),
        "hold_release": (data.get("resume") or {}).get("hold_release"),
        "entries": [
            {
                "session_id": e.get("session_id"),
                "park_state": e.get("state"),
                "resume_state": (e.get("resume") or {}).get("state", RS_PENDING),
                "kind": (e.get("resume") or {}).get("kind", ""),
                "transfer": (e.get("resume") or {}).get("transfer", ""),
                "reason": (e.get("resume") or {}).get("reason", ""),
            }
            for e in data.get("entries", [])
        ],
    }


def _picked(root: Path, manifest: Path | None) -> list[tuple[Path, dict[str, Any]]]:
    if manifest is None:
        return open_manifests(root)
    data = rp.load_manifest(manifest)
    return [] if data.get("phase") == "done" else [(manifest, data)]


def _advance(
    deps: ResumeDeps,
    root: Path,
    work: list[tuple[Path, dict[str, Any], str | None]],
    until: float,
    result: dict[str, Any],
) -> None:
    """Drive the manifests of *work* that have a mode: settle them all (offers only), finish
    the resolved ones, then wait for the terminal and open. A terminal that is not ready is
    *result*'s ``not_ready``, set while an entry still waits for it."""
    if not any(mode for _, _, mode in work):
        return
    bridge = deps.bridge()
    runs = [Resumer(deps, bridge, path, data, mode) for path, data, mode in work if mode]
    if not deps.start_successors:
        for one in runs:
            one.settle(until)
    for one in [one for one in runs if not one.pending()]:
        runs.remove(one)
        one.begin(until)
        one.finish()  # its hold never waits for a terminal
    if not runs:
        return
    why = _terminal(deps, root, until, runs, result)
    if not why:
        for one in runs:
            one.run(until)
        return
    if not deps.start_successors:
        for one in runs:
            one.without_terminal()
    if any(one.pending() for one in runs):
        result["not_ready"] = why


def resume(
    deps: ResumeDeps,
    *,
    manifest: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """One recovery run over the open manifests; the result (raises ``RuntimeError``)."""
    root = deps.root()
    boot = deps.boot_id()
    if not boot and not force:
        raise RuntimeError("cannot read the boot id — nothing resumed")
    result: dict[str, Any] = {"boot_id": boot, "dry_run": dry_run, "manifests": []}
    if dry_run:
        result["manifests"] = [
            _summary(p, d, mode_for(d, boot, force), mode_error(d, boot, force))
            for p, d in _picked(root, manifest)
        ]
        return result
    lock_root = manifest.parent if manifest is not None else root
    until = deps.monotonic() + TICK_SEC  # ONE budget: start, probe, opening, accept
    with _owner_locks(lock_root, _picked(root, manifest)) as park_held:
        # Reloaded UNDER the lock: a run that waited out another sees its writes.
        work = [
            (p, d, mode_for(d, boot, force))
            for p, d in _picked(root, manifest)
            if park_held or not d.get(rp.REOPEN_IDLE)  # one opened since: the next run
        ]
        _advance(deps, lock_root, work, until, result)
        for path, data, mode in work:
            error = mode_error(data, boot, force)
            result["manifests"].append(_summary(path, data, mode, error))
    result["reservation_cleanup"] = drain_reservations(deps.reservations)
    return result


def drain_reservations(reservations: Reservations) -> dict[str, Any]:
    """One bounded pass over the reboot reservation release queue (never raises)."""
    try:
        return reservations.drain()
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


def _print(result: dict[str, Any], as_json: bool, out: Any) -> None:
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False), file=out)
        return
    head = "dry run — " if result.get("dry_run") else ""
    if not result["manifests"]:
        print(f"{head}reboot-resume: no open manifest", file=out)
    for m in result["manifests"]:
        mode = m["mode"] or ("error" if m["error"] else "skipped (park of this boot not finished)")
        print(
            f"{head}reboot-resume {m['generation']} [{mode}] {m['phase']}: {m['counts']}", file=out
        )
        if m["error"]:
            print(f"  error: {m['error']}", file=out)
        if m.get("hold_release"):
            print(f"  tp hold: {m['hold_release']}", file=out)
        for e in m["entries"]:
            why = f" ({e['reason']})" if e.get("reason") else ""
            via = f" [{e['kind']} {e['transfer']}]" if e.get("transfer") else ""
            print(
                f"  {e['session_id']}  {e['park_state']} → {e['resume_state']}{via}{why}",
                file=out,
            )


def run(args: argparse.Namespace, deps: ResumeDeps | None = None) -> int:
    """``ccc reboot-resume`` entry point."""
    try:
        result = resume(
            deps or ResumeDeps(),
            manifest=Path(args.manifest).expanduser() if args.manifest else None,
            force=args.force,
            dry_run=args.dry_run,
        )
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print(result, args.json, sys.stdout)
    if result.get("not_ready"):
        print(f"not ready: {result['not_ready']}", file=sys.stderr)
        return EXIT_NOT_READY
    return 1 if any(m["error"] for m in result["manifests"]) else 0
