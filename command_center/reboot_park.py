#!/usr/bin/env python3
"""``ccc reboot-park`` — park every live interactive Claude session before a macOS update restart.

tp#3247 B3, reworked by B5b: a parked session comes back as a NEW session started from its
handoff (a deferred ``continue-session`` transfer), never by reopening the old conversation.
One run (a *generation*) does, in this order:

1. **Manifest first.** ``ccc snapshot`` is taken, then
   ``$CCC_HOME/command-center/reboot-park/<generation>.json`` (dir ``0700``, file ``0600``,
   ``mkstemp`` + ``fsync`` + ``os.replace``) is written with the boot id
   (``kern.bootsessionuuid``), the generation, the tp hold token (when given), the snapshot name and
   a park request (state ``pending``) for EVERY live interactive Claude session (UUID,
   account ``config_dir`` and its unique configured label, ``no_codex``, cwd, iTerm
   tab/pane, pid, tty) — BEFORE anything is typed anywhere. A session whose account is
   unknown, ambiguous or conflicted is recorded ``refused`` with the reason, never dropped.
   Headless (``sdk-cli``) and background sessions are not interactive and not inventoried.
   ``active.json`` beside the manifests marks the generation open for the hooks.
2. **Delivery** of the park request (:func:`park_request`):

   * an IDLE session through ``ccc send``'s path (:func:`bridge_send.run_send`) with the
     strict input-box guard (only a provably empty box) and the user-activity check;
   * a BUSY session through the Stop hook (:func:`stop_request`): at its next turn boundary
     the hook claims the generation's request once (an ``O_EXCL`` claim file) and blocks
     the stop with the request; a turn that never ends stays ``pending`` until the
     deadline. The parker takes the same claim before it types, so a session is asked
     once, by exactly one channel.
   * **late arrivals**: every pass rescans the live registry, and the ``SessionStart`` hook
     (:func:`session_start_notice`) enrolls a session started while the generation is
     open — for a scoped park (``-o``) only a session in its ``only`` list
     (:func:`in_scope`; tp#3281) — so it is asked before the deadline.

3. Per session, through recorded states, each written durably before the next side effect:
   ``pending`` → ``asked`` → ``handoff_valid`` (``<manifest dir>/<generation>/<sid>.md``
   exists, is non-empty and names the generation) → ``transfer_deferred`` (the preparation
   key ``<generation>:<sid>`` recorded first, then ``ccc continue-session start -X -s <sid>
   -A <label> -L -K <key> -f <file>`` stored the handoff as a deferred transfer; its id,
   target UUID and payload digest are recorded) → ``close_intent`` (the acknowledgment
   binds generation, process incarnation = pid + process start time, payload digest and
   the transcript stamp, taken with the session idle, nobody typing, an empty composer and
   nothing in flight) → ``exited`` (immediately before the SIGTERM every one of those is
   re-checked; the confirmed exit writes the clean-exit receipt B5a's launch authorization
   requires) → ``pane_closed`` (only after the pane is shown not to belong to another
   process; else the pane is kept, ``pane_kept`` says why).

   tp#3247 B10d, the proven pane owner: the inventory keeps every pane UUID (two entries may
   name one pane). Typing into a pane (and reading its composer for the acknowledgment and
   the SIGTERM) goes only to its uniquely proven current owner — a fresh pane read, the
   nearest registered process on its foreground ancestry, the incarnation recorded at the
   inventory (:func:`pane_owner`); closing it only when the exited session's pane shows no
   other owner. Ambiguous attribution leaves the pane untouched and records the session's
   ``coverage`` outcome (``pane_untouched``, the step and why).

   tp#3467 B9a, tty tabs (Ghostty, Terminal.app; tab key ``tty:<backend>:<tty>``): the
   owner is the one registered process on the tty, no other ``claude`` there, the tty's
   foreground that process's (:func:`tty_owner`), and the B6 terminal registry still
   recording that claude incarnation on that tty; the close goes through ``term-open close
   -b <backend>`` only while a process (the tab's shell) still holds the tty and no other
   session or ``claude`` runs on it. A session whose composer has no draft read
   (Terminal.app; Ghostty without ``bridge_draft_read`` or the launcher) is never parked:
   it is ``refused`` with reason ``close by hand: …`` (the Stop hook does not claim it
   either) and listed under ``close_by_hand`` in the summary (Q7 a).

   Any mismatch leaves the session running as ``hard`` with the reason, and its clean
   transfer is revoked (``continue-session abort``), so a stale handoff is never replayed.

   tp#3247 B5i, tp's reboot reservation (:mod:`reboot_reservations`): once the transfer is
   deferred the park reserves the source's tp holdings for its fixed target (``tp handoff
   -R``), retried from the step dispatch while unconfirmed; a lost prepare reply is
   recovered by the preparation key (source and generation validated). ``close_intent``
   records the confirmed reservation's transfer, and both SIGTERM branches (also the
   already-gone pid) require that confirmation, unexpired; the final deferred-state check
   and the SIGTERM hold the store's write lock, so a local abort cannot slip in between.
   Unconfirmed, the session keeps running (``transfer_deferred``) and turns ``hard`` at
   the deadline, never closed as clean.
4. **Deadline** (``-d``, default 20 min) — or the end of the run: every entry without a
   clean-exit receipt is ``hard`` (left running) and gets a bounded facts-only salvage
   payload stored as a deferred transfer (``continue-session start -L -F``), flagged
   ``degraded`` in the manifest (state ``salvage_deferred``). Its reservation waits
   (``pending``) until the clean one's release is confirmed (``released``/``none``) or no
   clean intent existed; tp's report of another owner is kept, never overwritten; a
   salvage left without one is flagged ``reservation_missing``.

**Running sessions only** (tp#3247 A3, 2026-12-12; ``ccc update-window`` and
``ccc reboot-park`` without ``-a``/``-o``): at the inventory every ``pending`` session that
is not RUNNING is recorded ``idle_skipped`` (:func:`skip_idle`) — never asked, never closed,
no transfer, not relaunched: a cold session stays cold. Fail safe: only a session proven
idle is skipped. RUNNING = not proven idle (registry ``busy``, ``shell`` with an open turn,
``waiting`` on a permission prompt or question, ``blocked``, a missing or unknown status, an
unreadable registry entry: :func:`mid_turn`, :func:`registry_recheck`) or anything in
flight (``inflight.inventory``: a background task, a subagent, anything unknown). The
session's own pure waits do not count (:func:`inflight.pure_wait`: exactly its ``tp
wake-wait`` doorbell or its keep-warm timer): they die with the session, tp types a wake into
an idle tab without a doorbell, and the session's next Stop arms both again. The same rule
holds for the typed request, the preparation, the close and the promotion
(:meth:`Parker._unsettled`); such a ``shell`` session is proven again right before the
keystroke and right before the SIGTERM (:func:`only_waits`), as a wait may end any moment.
A manifest that does not reopen idle sessions still counts the
doorbell as running at the inventory (:data:`DOORBELL_RUNS`): that session waits for work, so
it is parked and relaunched, not left behind. A skipped session that starts working
while the generation is open (its Stop hook fires, or a pass no longer sees it idle, a
permission prompt included) is promoted back to ``pending``;
sessions found after the inventory are parked as before.

**Idle sessions that reopen** (``park(reopen_idle=True)``, manifest field ``reopen_idle``,
default false): idle sessions are recorded the same way, a scoped park's and late arrivals
included, but ``ccc reboot-resume`` reopens each one after a proven restart. Such an entry
also carries its ``launch_profile`` and ``idle_at``. One without a transcript under its own
account is marked ``never_prompted`` (no account holds one and ccc recorded no prompt: it
reopens empty) or ``conversation_missing`` with the reason (it is never opened).

**Degraded mode** (tp#3247 B10a): a manifest carrying ``iterm_unresponsive`` (recorded by
``ccc update-window`` when its iTerm probe found iTerm2 not answering Apple events) parks
without typing and without a SIGTERM: no park request is typed (the Stop hook still claims
and asks a session at its turn boundary), no acknowledged session is signalled (it stays
running and is salvaged at the deadline); the claim, the handoff, the transfer, the
reservation and the deadline salvage are unchanged.

**Park without terminal proof** (tp#3247 B10b): a failed ``ccc snapshot`` is recorded on
the manifest (``snapshot_error``) and never moves an entry out of ``pending``, so the Stop
hook can still claim it. While ``snapshot_error`` is set (or an entry's typing is paused, see
below), each rescan pass retakes the snapshot at most once (bounded by
:data:`SNAPSHOT_RETAKE_SEC`, B10a's probe bound); a retake that succeeds clears the error and
binds pane UUID, tty and pid to every running entry that lacks them — only when a fresh pane
read proves the session the pane's one current owner (:func:`pane_owner`, B10d). ``no_tab``
of an entry that has never been bound is transient until the deadline, never ``hard``. After
an entry's first ``iterm_unreachable`` the parker stops typing to it (``typing_paused``)
until a later pass's snapshot succeeds; handoff listening (the Stop-hook claim, the handoff
file) goes on to the deadline. Without terminal proof (``no_tab`` / ``iterm_unreachable``):

* a validated handoff is prepared from registry and process identity alone (the registry
  row of the session with its pid and account, the recorded process incarnation, idle);
* the acknowledgment is taken the same way (incarnation, payload digest, transcript stamp,
  nothing in flight, the confirmed reservation) and marked ``terminal_proof: false``: it
  never leads to a SIGTERM (``close_intent`` and every pre-signal check still need the
  proven pane and its empty composer); a draft or a typing user seen later voids it
  (``ack_voided``);
* at the deadline such an entry — and any acknowledged one without exit proof — keeps its
  clean transfer (still ``deferred``, its reservation kept), marked ``exit_unconfirmed`` with
  the ack's transcript stamp, when the transcript is still unchanged. No salvage transfer is
  stored before the reboot (``continue-session`` keeps ONE live transfer per source): the
  entry becomes ``salvage_pending_resume`` with its ``salvage_key`` recorded. ``ccc
  reboot-resume`` launches the clean handoff only after a boot change with the stamp still
  equal; otherwise it aborts the clean transfer first, then prepares the salvage under that
  key and launches it degraded. A session that exits by itself after such an
  acknowledgment (incarnation gone, transcript unchanged, reservation confirmed) is
  ``exited`` with its receipt; its pane may stay open.

**One owner** (``reopen_idle`` manifests): once ``ccc reboot-resume`` has begun on one
(:func:`resume_begun`) no park touches it again. ``park(finish_only=True)`` is the first half
of ``ccc prepare-restart -u`` on an interrupted park: the leftovers are recorded, no session
is asked, signalled or closed (:meth:`Parker.close_book`).

``-g ID`` naming an existing manifest of THIS boot continues it from its recorded states (no
new snapshot, no new inventory) — the recovery path after an interrupted run.
``ccc reboot-resume`` consumes the manifest.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=too-many-lines  # one state machine + its hook side, kept together

import argparse
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .bridge_json import BridgeError
from .livestatus import pid_alive
from .relay_burst import REFUSAL_LINE

if TYPE_CHECKING:
    from .bridge_target import BridgeDeps
    from .models import LiveSession
    from .reboot_reservations import Reservations

#: Manifest schema version (2 = tp#3247 B5b: deferred transfers; 1 = B3, read only).
VERSION = 2
#: Versions :func:`load_manifest` reads (``ccc reboot-resume`` handles both).
READABLE_VERSIONS = frozenset({1, 2})
#: Default busy-session deadline in minutes (the plan's settled default).
DEFAULT_DEADLINE_MIN = 20
#: Manifest key of the degraded park mode (tp#3247 B10a): the iTerm probe's failure.
ITERM_UNRESPONSIVE = "iterm_unresponsive"
#: Seconds between two passes over the pending entries.
PASS_SEC = 10.0
#: Seconds one pass waits for a SIGTERMed pid to go away before moving on.
EXIT_WAIT_SEC = 10.0
#: Seconds one ``ccc continue-session`` call may take (``start -X`` waits ≤ 120 s for idle).
CCC_TIMEOUT_SEC = 300.0
#: Seconds the end of the run (revoke, salvage, their reservations) may spend on tp calls.
FINISH_BUDGET_SEC = 120.0
DIR_MODE = 0o700
FILE_MODE = 0o600

ST_PENDING = "pending"
ST_REFUSED = "refused"
ST_ASKED = "asked"
ST_HANDOFF_VALID = "handoff_valid"
ST_TRANSFER_DEFERRED = "transfer_deferred"
ST_CLOSE_INTENT = "close_intent"
ST_EXITED = "exited"
ST_PANE_CLOSED = "pane_closed"
ST_HARD = "hard"
ST_SALVAGE_DEFERRED = "salvage_deferred"
#: tp#3247 B10b: validated handoff without exit proof — the clean transfer stays deferred,
#: the salvage is prepared by ``ccc reboot-resume`` under the recorded ``salvage_key``.
ST_SALVAGE_PENDING_RESUME = "salvage_pending_resume"
#: Not running at the inventory (idle or waiting, nothing in flight): never asked, never
#: closed, no transfer, not relaunched (tp#3247 A3, 2026-12-12: cold stays cold).
ST_IDLE_SKIPPED = "idle_skipped"
#: States no further pass changes (``hard`` still gets its salvage at the end of the run;
#: an ``idle_skipped`` session that wakes is promoted back to ``pending`` by the rescan).
FINAL_STATES = frozenset(
    {
        ST_PANE_CLOSED,
        ST_HARD,
        ST_REFUSED,
        ST_SALVAGE_DEFERRED,
        ST_SALVAGE_PENDING_RESUME,
        ST_IDLE_SKIPPED,
    }
)
#: States whose session is still running (the deadline turns them ``hard``).
RUNNING_STATES = frozenset(
    {ST_PENDING, ST_ASKED, ST_HANDOFF_VALID, ST_TRANSFER_DEFERRED, ST_CLOSE_INTENT}
)

#: Who claimed a generation's park request of a session (the claim file's first word).
OWNER_PARK = "park"
OWNER_STOP_HOOK = "stop_hook"
#: The salvage transfer's preparation key is ``<generation>:<sid><SALVAGE_SUFFIX>``.
SALVAGE_SUFFIX = ".salvage"

#: A send that typed something but could not be correlated still counts as asked.
_TYPED_CODES = frozenset({"delivery_unknown"})
#: Refusals that mean the session is gone or not ours any more: ``hard`` at once.
_GONE_CODES = frozenset({"not_running", "background", "account_conflict"})
#: Refusals before the SIGTERM that prove nothing changed — retried, never ``hard``.
_TRANSIENT_CODES = frozenset({"input_unknown", "iterm_unreachable", "ps_unreadable"})
#: tp#3247 B10b: refusals that mean "no terminal proof right now", not a mismatch.
_NO_TERMINAL_CODES = frozenset({"no_tab", "iterm_unreachable"})
#: Composer refusals that show the person engaging after the handoff (B10b: they void an
#: acknowledgment taken without terminal proof).
_DRAFT_CODES = frozenset({"input_not_empty", "user_active"})
#: Hard bound on one snapshot retake (tp#3247 B10b; B10a's iTerm probe bound).
SNAPSHOT_RETAKE_SEC = 45.0
#: Entry key: typed retries stopped after an ``iterm_unreachable`` (until a snapshot works).
TYPING_PAUSED = "typing_paused"
#: Entry key: the deadline kept the clean transfer, no exit proof (resume decides).
EXIT_UNCONFIRMED = "exit_unconfirmed"

#: tp#3247 B10d: the pane-owner proof's refusals. Typing into or closing a pane goes only
#: to its uniquely proven current owner; any other answer leaves the pane untouched.
OWNER_OTHER = "pane_owner_other"
OWNER_AMBIGUOUS = "pane_owner_ambiguous"
#: The coverage outcome recorded on a session whose pane was left untouched (B10d).
COVERAGE_PANE_UNTOUCHED = "pane_untouched"
#: tp#3467 B9a (Q7 a): a session whose composer ccc cannot read (a tty tab without a draft
#: read) is never parked: refused with this reason prefix, and the entry key names why.
CLOSE_BY_HAND = "close by hand"
CLOSE_BY_HAND_KEY = "close_by_hand"
#: Manifest key: idle sessions reopen after a proven restart (default false).
REOPEN_IDLE = "reopen_idle"
#: Set on the entry an ``activity`` probe gets, never recorded: the session's own ``tp
#: wake-wait`` doorbell counts as work, because this manifest would not reopen the session.
DOORBELL_RUNS = "doorbell_runs"
#: Entry marks of an idle session without a transcript (``reopen_idle`` manifests only).
NEVER_PROMPTED = "never_prompted"
CONVERSATION_MISSING = "conversation_missing"
#: Bound of the foreground-ancestry walk (a cycle or a runaway table stops it).
_ANCESTRY_MAX = 64

_GEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")


# --------------------------------------------------------------------------- #
# Seams
# --------------------------------------------------------------------------- #
def _default_bridge() -> BridgeDeps:
    from . import bridge_target

    return bridge_target.default_deps()


def _default_snapshot() -> str:
    """Take a ``ccc snapshot``; its file name (raises ``RuntimeError`` on failure)."""
    from . import snapshot

    return snapshot.write_snapshot(snapshot._capture()).name  # pylint: disable=protected-access


def _default_send(
    bridge: BridgeDeps, session_id: str, text: str, waits_only: Callable[[], str]
) -> dict[str, Any]:
    from . import bridge_send

    return bridge_send.run_send(bridge, session_id, text, strict_input=True, waits_only=waits_only)


def _default_close_pane(iterm_session_id: str) -> str:
    """Close the iTerm pane/tab, or a tty tab through ``term-open close -b <backend>``
    (tp#3467 B9a: that tab only, never a sibling split or the window)."""
    from . import bridge_target, terminal

    ref = bridge_target.parse_tty_tab(iterm_session_id)
    if ref is not None:
        return "tab" if terminal.term_close(ref[0], ref[1]) else ""
    return terminal.close_iterm_session(iterm_session_id)


def _default_pid_start(pid: int) -> str:
    from . import terminal

    return terminal.pid_start(pid)


def _default_root() -> Path:
    from . import config

    return config.app_home() / "reboot-park"


def _default_no_codex(session_id: str) -> bool:
    from .store import Store

    with Store() as store:
        row = store.get(session_id)
    return bool(row is not None and row.no_codex)


def _default_launch_profile(session_id: str) -> str:
    from .accounts import session_launch_profile
    from .store import Store

    with Store() as store:
        return session_launch_profile(store.get(session_id))


def own_transcript(entry: dict[str, Any]) -> Path | None:
    """*entry*'s transcript under its recorded account, never another account's."""
    from .livestatus import find_transcript

    config_dir = str(entry.get("config_dir") or "")
    if not config_dir:
        return None
    projects = Path(config_dir).expanduser() / "projects"
    return find_transcript([projects], str(entry.get("cwd") or ""), str(entry["session_id"]))


def _default_conversation(entry: dict[str, Any]) -> str:
    """``""`` when the session's account holds its readable transcript,
    :data:`NEVER_PROMPTED` when no account holds one and ccc recorded no prompt or answer,
    else why its conversation is missing (a failed lookup included: fail closed)."""
    from . import config
    from .livestatus import find_transcript
    from .store import Store

    sid = str(entry["session_id"])
    try:
        own = own_transcript(entry)
        if own is not None:
            return "" if os.access(own, os.R_OK) else "its transcript is unreadable"
        homes = [Path(p).expanduser() / "projects" for p in config.claude_config_dirs().values()]
        if find_transcript(homes, str(entry.get("cwd") or ""), sid) is not None:
            return "its transcript lies only under another account"
        with Store() as store:
            row = store.get(sid)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return f"its transcript could not be looked up ({type(exc).__name__})"
    if row is not None and (row.prompt_count or row.last_response_at):
        return "no transcript, although ccc recorded a prompt"
    return NEVER_PROMPTED


def _default_account_label(config_dir: str) -> tuple[str, str]:
    """``(label, "")`` when *config_dir* maps to exactly one configured label, else
    ``("", reason)`` — a deferred transfer's route needs one unique label (tp#3247 B5a)."""
    from . import accounts, config

    labels = sorted(
        name
        for name, path in config.claude_config_dirs().items()
        if accounts.same_config_dir(str(path), config_dir)
    )
    if not labels:
        return "", "unknown_account: no configured label for the session's account"
    if len(labels) > 1:
        return "", "ambiguous_account: configured as " + ", ".join(labels)
    return labels[0], ""


def _default_ccc(argv: list[str]) -> tuple[int, str, str]:
    """Run ``ccc continue-session <argv>``: ``(exit code, stdout, stderr)``.

    The same interpreter and package as this parker; the session-id env is dropped, so
    the source is only ever the one ``-s`` names.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")
    }
    env["AI_NO_AUTOCOMMIT"] = "1"
    cmd = [sys.executable, "-m", "command_center", "continue-session", *argv]
    try:
        proc = subprocess.run(  # noqa: S603  # fixed argv, no shell
            cmd,
            capture_output=True,
            text=True,
            timeout=CCC_TIMEOUT_SEC,
            check=False,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _default_reservations() -> Reservations:
    from .reboot_reservations import Reservations

    return Reservations()


def _default_inflight(entry: dict[str, Any]) -> list[str]:
    """What the session still has in flight (``[]`` = nothing): the in-flight inventory
    ``continue-session`` uses (``inflight.inventory``), read-only, and whatever it lets
    pass that is no pure wait (:func:`inflight.beyond_waits`)."""
    from . import inflight
    from .adapters.claude import ClaudeAdapter
    from .continue_session import Source, peek_inventory
    from .store import Store

    adapter = ClaudeAdapter()
    sid, cwd, config_dir = str(entry["session_id"]), str(entry["cwd"]), str(entry["config_dir"])
    src = Source(
        session_id=sid,
        cwd=cwd,
        config_dir=config_dir,
        label=str(entry.get("account") or ""),
        pid=int(entry["pid"]),
        transcript=adapter.transcript_path(cwd, sid, config_dir or None),
    )
    with Store() as store:
        inv = peek_inventory(adapter, store, src)
    if inv.clear:
        return inflight.beyond_waits(inv, inflight.pure_wait(sid))
    return [*inv.reasons, *inv.unknown_processes()]


def mid_turn(raw_status: str, turn_open: Callable[[], bool | None]) -> str:
    """Why a registry *raw_status* does not prove the session idle (``""`` = it does: its
    turn ended): the ONE rule of the inventory (:func:`_default_activity`) and of the
    open-generation re-check (``_Run._woken``). Fail safe: only a positively idle status
    is ``""`` — ``idle``, or ``shell`` whose transcript shows no open turn (a background
    shell after the turn, :func:`livestatus.effective_status`). Everything else is RUNNING
    (parked and relaunched):

    * ``busy``, or ``shell`` with an open or unknown turn (*turn_open* is asked only for
      ``shell``);
    * ``waiting`` (any ``wait…`` status): a dialog holds the turn — a permission prompt, or
      a question the model asked;
    * ``blocked``: ccc's status word for a session that needs a person before it continues
      (input or an approval, a login, billing or a rate limit; a background job's
      ``blocked``/``failed`` state). The registry does not write it, and it proves no
      ended turn;
    * a missing (empty) or unknown status.
    """
    from .livestatus import BUSY_RAW_STATUSES, effective_status

    raw = (raw_status or "").strip().lower()
    if raw.startswith("wait"):
        return f"mid-turn ({raw}: a permission prompt or question holds the turn)"
    turn = turn_open() if raw == "shell" else None
    status = effective_status(raw, turn)
    if status == "idle":
        return ""
    if status in BUSY_RAW_STATUSES:
        return f"mid-turn ({raw})"
    if raw == "blocked":
        return "blocked (needs a person before it continues): not proven idle"
    if not raw:
        return "status missing: not proven idle"
    return f"status unknown ({raw}): not proven idle"[:300]


def _is_shell(raw_status: str) -> bool:
    """The registry's ``shell``: a shell tool runs, or background shells outlive the turn."""
    return raw_status.strip().lower() == "shell"


def registry_recheck(entry: dict[str, Any], turn_open: Callable[[], bool | None]) -> str:
    """Why the session's registry entry, re-read now, does not prove it idle (``""`` = it
    does). The inventory's parse reads a missing ``status`` as ``idle``, so the idle verdict
    asks the file itself: an unreadable entry, one of another session, or one without a
    ``status`` counts as RUNNING (fail safe); otherwise the fresh status goes through
    :func:`mid_turn`."""
    config_dir = str(entry.get("config_dir") or "")
    if not config_dir:
        return "registry entry unreadable (no account directory): not proven idle"
    path = Path(config_dir) / "sessions" / f"{int(entry['pid'])}.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"registry entry unreadable ({type(exc).__name__}): not proven idle"
    if not isinstance(doc, dict) or str(doc.get("sessionId") or "") != str(entry["session_id"]):
        return "registry entry unreadable (not this session's): not proven idle"
    if "status" not in doc:
        return "status missing: not proven idle"
    return mid_turn(str(doc.get("status") or ""), turn_open)


def _default_activity(entry: dict[str, Any]) -> str:
    """Why the session counts as RUNNING (``""`` = not running: its turn ended and it waits
    for the next message, nothing in flight). Read-only; anything unreadable fails closed
    (running).

    * not proven idle (:func:`mid_turn` on the inventory's status, then
      :func:`registry_recheck` on the registry file): ``busy``, ``shell`` with an open turn,
      ``waiting`` (a permission prompt or a question holds the turn), ``blocked``, a missing
      or unknown status, or an unreadable registry entry;
    * in flight: ``inflight.inventory`` has a veto reason — a background Bash task, a
      subagent, a child ``claude``, or something unknown. Only the session's own pure waits
      never count (:func:`inflight.pure_wait`; with :data:`DOORBELL_RUNS` the doorbell
      does); the work is named in ``[…]``.
    """
    try:
        from . import inflight
        from .adapters.claude import ClaudeAdapter, transcript_turn_in_flight
        from .store import Store

        adapter = ClaudeAdapter()
        sid, cwd = str(entry["session_id"]), str(entry["cwd"])
        # an idle candidate known to have no transcript is judged by its processes alone
        absent = bool(entry.get(NEVER_PROMPTED) or entry.get(CONVERSATION_MISSING))
        config_dir = str(entry.get("config_dir") or "") or None
        transcript = None if absent else adapter.transcript_path(cwd, sid, config_dir)

        def turn_open() -> bool | None:
            return transcript_turn_in_flight(transcript) if transcript else None

        why = mid_turn(str(entry.get("raw_status") or ""), turn_open) or registry_recheck(
            entry, turn_open
        )
        if why:
            return why
        waits = inflight.pure_wait(sid, doorbell=not entry.get(DOORBELL_RUNS))
        with Store() as store:
            inv = inflight.inventory(
                adapter,
                int(entry["pid"]),
                transcript,
                active_subagents=store.active_subagents(sid),
                subagent_started_at=store.subagent_started_at(sid),
                disposable_shell=waits,
            )
        work = inflight.beyond_waits(inv, waits)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return f"activity unknown ({type(exc).__name__}: {exc})"[:300]
    reasons = [r for r in inv.reasons if not (absent and r == inflight.REASON_NO_TRANSCRIPT)]
    if not reasons and not work:
        return ""
    named = f" [{'; '.join(work)}]" if work else ""
    return ("in flight: " + ("; ".join(reasons) or "a background task") + named)[:300]


def _own_stamp(entry: dict[str, Any]) -> tuple[int, int] | None:
    path = own_transcript(entry)
    if path is None:
        return None
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def only_waits(
    activity: Callable[[dict[str, Any]], str], entry: dict[str, Any]
) -> Callable[[], str]:
    """The proof that the session of *entry* only waits (``""``), else why not: the park's own
    rule (*activity*), read anew on every call. For ONE box read, typed request or close: a
    later call also refuses when the transcript changed since the first one, because a whole
    turn may have run in between."""
    first: list[tuple[int, int] | None] = []

    def proof() -> str:
        try:
            if not first:
                first.append(_own_stamp(entry))
            why = activity(entry)
            if not why and _own_stamp(entry) != first[0]:
                why = "a turn ran since the first check"
        except OSError as exc:
            why = f"its transcript is unreadable ({type(exc).__name__})"
        return why

    return proof


#: The answers of :func:`compare_boots`.
BOOT_SAME = "same"
BOOT_OTHER = "other"
BOOT_UNKNOWN = "unknown"
_BOOT_UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def _is_boot_uuid(value: str) -> bool:
    return bool(_BOOT_UUID_RE.fullmatch(value))


def boot_id() -> str:
    """This boot's identity: ``kern.bootsessionuuid`` on macOS, ``/proc``'s boot id on Linux
    (``""``: unreadable). Never ``kern.boottime``: its value shifts with clock corrections
    while the machine stays up, which would look like a restart."""
    if sys.platform != "darwin":
        try:
            return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    exe = "/usr/sbin/sysctl" if os.path.exists("/usr/sbin/sysctl") else "sysctl"
    try:
        out = subprocess.run(
            [exe, "-n", "kern.bootsessionuuid"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    found = (out or "").strip()
    return found if _is_boot_uuid(found) else ""


def compare_boots(recorded: Any, current: str) -> str:
    """The ONE decision whether a manifest's *recorded* boot id names the *current* boot:
    :data:`BOOT_OTHER` (a proven restart: both are UUIDs and differ), :data:`BOOT_SAME`, or
    :data:`BOOT_UNKNOWN` (an id is empty or no UUID, e.g. an old ``kern.boottime`` value)."""
    old = str(recorded or "")
    if not (_is_boot_uuid(old) and _is_boot_uuid(current)):
        return BOOT_UNKNOWN
    return BOOT_SAME if old.lower() == current.lower() else BOOT_OTHER


def boot_unknown_reason(recorded: Any, current: str) -> str:
    """The error text of a :data:`BOOT_UNKNOWN` comparison."""
    return (
        f"cannot tell whether the machine restarted (manifest boot id {recorded or 'missing'}, "
        f"current {current or 'unreadable'}) — manifest left unchanged"
    )


@dataclass
class ParkDeps:  # pylint: disable=too-many-instance-attributes  # one seam per side effect
    """Every side effect of ``ccc reboot-park`` (replaced wholesale in tests)."""

    bridge: Callable[[], BridgeDeps] = _default_bridge
    snapshot: Callable[[], str] = _default_snapshot
    send: Callable[[BridgeDeps, str, str, Callable[[], str]], dict[str, Any]] = _default_send
    close_pane: Callable[[str], str] = _default_close_pane
    kill: Callable[[int, int], None] = os.kill
    pid_alive: Callable[[int], bool] = pid_alive
    pid_start: Callable[[int], str] = _default_pid_start
    boot_id: Callable[[], str] = boot_id
    root: Callable[[], Path] = _default_root
    no_codex: Callable[[str], bool] = _default_no_codex
    launch_profile: Callable[[str], str] = _default_launch_profile
    conversation: Callable[[dict[str, Any]], str] = _default_conversation
    account_label: Callable[[str], tuple[str, str]] = _default_account_label
    ccc: Callable[[list[str]], tuple[int, str, str]] = _default_ccc
    inflight: Callable[[dict[str, Any]], list[str]] = _default_inflight
    activity: Callable[[dict[str, Any]], str] = _default_activity
    reservations: Reservations = field(default_factory=_default_reservations)
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    extra: dict[str, Any] = field(default_factory=dict)


def bounded_snapshot(
    take: Callable[[], str], timeout: float = SNAPSHOT_RETAKE_SEC
) -> tuple[str, str]:
    """``(name, "")`` of one snapshot taken under a hard *timeout*, else ``("", why)``: a
    snapshot that raises or does not answer in time failed (tp#3247 B10b)."""
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["name"] = take()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            box["error"] = f"{type(exc).__name__}: {exc}"[:300]

    worker = threading.Thread(target=work, name="park-snapshot", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        return "", f"snapshot: no answer within {timeout:g} s"
    if box.get("error") or not box.get("name"):
        return "", str(box.get("error") or "snapshot: no name returned")
    return str(box["name"]), ""


def transcript_stamp(bridge: BridgeDeps, entry: dict[str, Any]) -> list[int] | None:
    """The transcript identity ``[inode, mtime_ns, size]`` of *entry*'s session (``None`` =
    unreadable): what an acknowledgment binds and ``ccc reboot-resume`` compares."""
    path = bridge.transcript(
        str(entry.get("cwd") or ""), str(entry["session_id"]), str(entry.get("config_dir") or "")
    )
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return [st.st_ino, st.st_mtime_ns, st.st_size]


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #
def new_generation(now: datetime) -> str:
    """A fresh generation id: ``<UTC stamp>-<6 hex>``."""
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"


def manifest_path(root: Path, generation: str) -> Path:
    return root / f"{generation}.json"


def handoff_path(root: Path, generation: str, session_id: str) -> Path:
    return root / generation / f"{session_id}.md"


def active_path(root: Path) -> Path:
    """The open-generation marker the hooks read (``{generation, deadline_at}``)."""
    return root / "active.json"


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    os.chmod(path, DIR_MODE)


def write_manifest(path: Path, data: dict[str, Any]) -> None:
    """Atomically and durably write *data* (``0600``; ``mkstemp`` + ``fsync`` + ``os.replace``)."""
    _ensure_dir(path.parent)
    handle, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    dir_fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def load_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") not in READABLE_VERSIONS:
        raise ValueError(
            f"{path}: not a reboot-park manifest (versions {sorted(READABLE_VERSIONS)})"
        )
    return data


class ParkBusy(RuntimeError):
    """Another process owns the manifests right now (:func:`park_lock` is held)."""


def resume_begun(data: dict[str, Any]) -> bool:
    """``ccc reboot-resume`` has begun on this ``reopen_idle`` manifest: it alone goes on."""
    return bool(data.get(REOPEN_IDLE) and (data.get("resume") or {}).get("started_at"))


@contextmanager
def park_lock(root: Path) -> Iterator[None]:
    """One parker at a time (``flock`` on ``<root>/.lock``; refuses when held)."""
    _ensure_dir(root)
    fd = os.open(str(root / ".lock"), os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ParkBusy("another `ccc reboot-park` is running") from exc
        yield
    finally:
        os.close(fd)


def _write_new(path: Path, text: str) -> bool:
    """Create *path* exclusively (``0600``, fsynced); ``False`` when it already exists."""
    _ensure_dir(path.parent)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    return True


# --------------------------------------------------------------------------- #
# Claims and enrollment (shared by the parker and the hooks)
# --------------------------------------------------------------------------- #
def claim_path(root: Path, generation: str, session_id: str) -> Path:
    return root / generation / "claims" / session_id


def enroll_dir(root: Path, generation: str) -> Path:
    return root / generation / "enroll"


def take_claim(root: Path, generation: str, session_id: str, owner: str, at: str) -> bool:
    """Claim the generation's park request of *session_id* for *owner* — exactly once."""
    return _write_new(claim_path(root, generation, session_id), f"{owner} {at}\n")


def claim_owner(root: Path, generation: str, session_id: str) -> str:
    """Who claimed the request (``""`` = nobody yet)."""
    try:
        text = claim_path(root, generation, session_id).read_text(encoding="utf-8")
    except OSError:
        return ""
    return (text.split() or [""])[0]


def drop_claim(root: Path, generation: str, session_id: str) -> None:
    """Hand the parker's own claim back (a send that typed nothing)."""
    claim_path(root, generation, session_id).unlink(missing_ok=True)


def enroll(
    root: Path, generation: str, session_id: str, *, cwd: str, config_dir: str, source: str, at: str
) -> bool:
    """Record *session_id* as a late arrival of the generation (``False`` = already enrolled)."""
    doc = {
        "session_id": session_id,
        "cwd": cwd,
        "config_dir": config_dir,
        "source": source,
        "at": at,
    }
    return _write_new(enroll_dir(root, generation) / f"{session_id}.json", json.dumps(doc) + "\n")


def open_generation(root: Path, now: datetime) -> dict[str, Any] | None:
    """The generation an active park run holds open (``None`` = none, or past its deadline)."""
    try:
        doc = json.loads(active_path(root).read_text(encoding="utf-8"))
        generation = str(doc["generation"])
        deadline = datetime.fromisoformat(str(doc["deadline_at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not _GEN_RE.match(generation) or now >= deadline:
        return None
    return doc


def _hook_now() -> datetime:
    return datetime.now(UTC)


def in_scope(data: dict[str, Any], session_id: str) -> bool:
    """Whether the generation's manifest parks *session_id* (tp#3281).

    ``only`` missing, ``null`` or ``[]`` = every session; a list = exact membership; any
    other type fails closed (no park action).
    """
    only = data.get("only")
    if only is None or only == []:
        return True
    return isinstance(only, list) and session_id in only


def _scoped(data: dict[str, Any]) -> bool:
    """A scoped park (``-o``): its texts say ``this session``, not ``every session``."""
    return bool(data.get("only"))


def _hook_manifest(
    root: Path, session_id: str, when: datetime
) -> tuple[str, dict[str, Any]] | None:
    """The open generation and its manifest for a hook, ``None`` = nothing to do (no open
    generation, a malformed sid, an unreadable manifest or a session outside the scope)."""
    doc = open_generation(root, when)
    if doc is None or not _SID_RE.match(session_id):
        return None
    generation = str(doc["generation"])
    try:
        data = load_manifest(manifest_path(root, generation))
    except (OSError, ValueError):
        return None
    if not in_scope(data, session_id):
        return None
    return generation, data


def stop_request(session_id: str, *, root: Path, now: datetime | None = None) -> str | None:
    """The Stop hook's side: the park request to block this stop with, claimed once.

    Only for an in-scope session the open generation's manifest holds as ``pending`` — or
    as ``idle_skipped``: a turn boundary proves it works again, and the parker promotes it
    on its next pass; an in-scope session it does not hold yet is enrolled (the parker
    records it on its next pass, and the next turn boundary claims it). ``None`` = nothing
    to do.
    """
    when = now or _hook_now()
    found = _hook_manifest(root, session_id, when)
    if found is None:
        return None
    generation, data = found
    entry = next((e for e in data.get("entries", []) if e.get("session_id") == session_id), None)
    stamp = when.isoformat(timespec="seconds")
    if entry is None:
        enroll(root, generation, session_id, cwd="", config_dir="", source="stop", at=stamp)
        return None
    if entry.get("state") not in (ST_PENDING, ST_IDLE_SKIPPED):
        return None  # an idle_skipped one ends a turn: it works again (the parker promotes it)
    if entry.get(CLOSE_BY_HAND_KEY):
        return None  # tp#3467 B9a: never parked (no draft read): the parker refuses it
    if not take_claim(root, generation, session_id, OWNER_STOP_HOOK, stamp):
        return None
    return park_request(
        generation, handoff_path(root, generation, session_id), scoped=_scoped(data)
    )


def session_start_notice(
    session_id: str,
    *,
    root: Path,
    cwd: str,
    config_dir: str,
    source: str,
    now: datetime | None = None,
) -> str | None:
    """The ``SessionStart`` hook's side: enroll a session started while a generation is
    open; the context note for it (``None`` = no open generation, out of the park's scope
    or already known)."""
    when = now or _hook_now()
    found = _hook_manifest(root, session_id, when)
    if found is None:
        return None
    generation, data = found
    if any(e.get("session_id") == session_id for e in data.get("entries", [])):
        return None
    stamp = when.isoformat(timespec="seconds")
    if not enroll(
        root, generation, session_id, cwd=cwd, config_dir=config_dir, source=source, at=stamp
    ):
        return None
    which = "this session" if _scoped(data) else "every session"
    return (
        f"[ccc reboot-park {generation}] A macOS update restart is coming and ccc is parking "
        f"{which}. Start no long work: ccc will ask this session for a handoff shortly."
    )


# --------------------------------------------------------------------------- #
# Inventory
# --------------------------------------------------------------------------- #
def interactive_claude(live: LiveSession) -> bool:
    """A live interactive Claude session a person runs in a tab (headless/background: no)."""
    return (
        bool(live.alive)
        and live.kind == "interactive"
        and live.entrypoint == "cli"
        and live.agent == "claude"
    )


def parkable(live: LiveSession) -> bool:
    """An interactive Claude session with an unconflicted account (B3's rule)."""
    return interactive_claude(live) and not live.conflict and bool(live.config_dir)


def _tab_parts(iterm_session_id: str) -> tuple[str, str]:
    """``("w0t1", "<UUID>")`` from ``w0t1p0:<UUID>``; ``("", UUID)`` for a bare UUID."""
    from . import bridge_target, tab_titles

    if bridge_target.parse_tty_tab(iterm_session_id) is not None:
        return "", ""  # a tty tab (tp#3467 B9a) has no iTerm tab or pane id
    head = iterm_session_id.split(":", 1)[0] if ":" in iterm_session_id else ""
    tab = head.rsplit("p", 1)[0] if "p" in head else head
    return tab, tab_titles.uuid_of(iterm_session_id)


def _claude_program(row: Any) -> bool:
    """*row*'s argv[0] is the ``claude`` CLI (the program name, never a path substring)."""
    head = str(getattr(row, "command", "") or "").split(maxsplit=1)
    return bool(head) and os.path.basename(head[0]) == "claude"


def _ancestry(pid: int, table: dict[int, Any]) -> list[int]:
    """*pid* and its parents, nearest first (bounded; stops at a pid the table lacks)."""
    chain: list[int] = []
    current = pid
    while current > 0 and current not in chain and len(chain) < _ANCESTRY_MAX:
        chain.append(current)
        row = table.get(current)
        current = row.ppid if row is not None else 0
    return chain


def pane_owner(  # pylint: disable=too-many-return-statements  # one per refusal
    pane: dict[str, str] | None, table: dict[int, Any], lives: Sequence[LiveSession]
) -> tuple[LiveSession | None, str, str]:
    """``(owner, code, why)``: the ONE live session that owns *pane* right now (tp#3247 B10d).

    *pane* is a fresh ``tab_vars`` read (``tty``, ``jobPid``), *table* a fresh ``ps`` table,
    *lives* the fresh registry. The owner is the nearest registered process on the
    foreground job's ancestry: a nested Claude started inside another one owns the pane,
    its outer session does not. No owner (``code`` :data:`OWNER_AMBIGUOUS`) when the pane is
    unreadable, the foreground is not on the pane's tty, an unregistered ``claude`` sits
    nearer the foreground than any registered one, two registry rows name that process, or
    no registered process is on the ancestry at all.
    """
    from . import snapshot, terminal

    if pane is None:
        return None, OWNER_AMBIGUOUS, "the pane could not be read"
    tty = snapshot.normalize_tty(pane.get("tty"))
    job = str(pane.get("jobPid") or "")
    if not tty or not job.isdigit():
        return None, OWNER_AMBIGUOUS, "the pane shows no tty or foreground process"
    if terminal.pid_tty(int(job), table) != tty:
        return None, OWNER_AMBIGUOUS, f"the foreground pid {job} is not on {tty}"
    alive = [s for s in lives if s.alive and s.pid > 0]
    for pid in _ancestry(int(job), table):
        rows = [s for s in alive if s.pid == pid]
        if len(rows) > 1:
            names = ", ".join(sorted(s.session_id for s in rows))
            return None, OWNER_AMBIGUOUS, f"registry rows {names} share the pane's pid {pid}"
        if rows:
            return rows[0], "", ""
        if _claude_program(table.get(pid)):
            return None, OWNER_AMBIGUOUS, f"an unregistered claude (pid {pid}) runs in the pane"
    return None, OWNER_AMBIGUOUS, "no registered session is the pane's foreground"


def tty_owner(
    tty: str, table: dict[int, Any], lives: Sequence[LiveSession]
) -> tuple[LiveSession | None, str, str]:
    """``(owner, code, why)``: the ONE live session that owns the tty tab on *tty* (tp#3467
    B9a: Ghostty / Terminal.app have no pane read, so the tty stands in for it).

    The owner is the one registered live process on *tty*; no owner
    (:data:`OWNER_AMBIGUOUS`) when none or several registered processes run there (a nested
    Claude included), an unregistered ``claude`` runs there too, or the tty's foreground
    process group is not that process or its children (:func:`terminal.tty_foreground_is`).
    """
    from . import terminal

    if not tty:
        return None, OWNER_AMBIGUOUS, "no tty is known for the tab"
    alive = [s for s in lives if s.alive and s.pid > 0 and terminal.pid_tty(s.pid, table) == tty]
    if len(alive) != 1:
        names = ", ".join(sorted(s.session_id for s in alive)) or "no registered session"
        return None, OWNER_AMBIGUOUS, f"{names} on {tty}: no one owner"
    owner = alive[0]
    stray = sorted(
        pid
        for pid, row in table.items()
        if pid != owner.pid and terminal.pid_tty(pid, table) == tty and _claude_program(row)
    )
    if stray:
        return None, OWNER_AMBIGUOUS, f"an unregistered claude (pid {stray[0]}) runs on {tty}"
    if not terminal.tty_foreground_is(owner.pid, tty, table):
        return None, OWNER_AMBIGUOUS, f"the foreground of {tty} is not pid {owner.pid}'s claude"
    return owner, "", ""


def no_draft_read(bridge: BridgeDeps, tab: str, refusal: BridgeError | None = None) -> str:
    """Why ccc cannot prove the composer of *tab* empty (``""`` = it can; tp#3467 B9a).

    An iTerm tab has its screen read. A tty tab has a draft read only on Ghostty with config
    ``bridge_draft_read`` on and the external launcher found; Terminal.app never. A
    ``no_input_channel`` *refusal* of :func:`bridge_target.tab_for` (Terminal.app, no
    launcher) has none either. Such a session is never parked: it is listed
    :data:`CLOSE_BY_HAND` instead of guessing its composer is empty (Q7 a)."""
    from . import bridge_target

    if refusal is not None:
        return refusal.message if refusal.code == "no_input_channel" else ""
    ref = bridge_target.parse_tty_tab(tab)
    if ref is None:
        return ""
    if ref[0] != bridge_target.DRAFT_READ_BACKEND:
        return f"a {ref[0]} tab on {ref[1]} has no draft read"
    if not bridge.draft_read():
        return f"the Ghostty tab on {ref[1]} has no draft read (config bridge_draft_read off)"
    if not bridge.input_channel():
        return "the external launcher (config term_open_cmd) was not found"
    return ""


def _account(deps: ParkDeps, live: LiveSession) -> tuple[str, str]:
    """``(label, refusal)`` of *live*'s account (a refusal records the entry ``refused``)."""
    if live.conflict:
        return "", "account_conflict: the session's account is conflicted"
    if not live.config_dir:
        return "", "unknown_account: the session's account directory is unknown"
    return deps.account_label(live.config_dir)


def _entry(deps: ParkDeps, bridge: BridgeDeps, live: LiveSession, table: Any) -> dict[str, Any]:
    """One manifest entry for *live*: ``pending``, or ``refused`` with the account reason."""
    from . import bridge_target, terminal

    try:
        tab_id = bridge_target.tab_for(bridge, live)
    except BridgeError as exc:
        tab_id, note, by_hand = "", exc.code, no_draft_read(bridge, "", exc)
    else:
        note, by_hand = "", no_draft_read(bridge, tab_id)
    tab, pane = _tab_parts(tab_id)
    label, refusal = _account(deps, live)
    return {
        **({CLOSE_BY_HAND_KEY: by_hand} if by_hand else {}),
        "session_id": live.session_id,
        "config_dir": live.config_dir,
        "account": label,
        "no_codex": deps.no_codex(live.session_id),
        "cwd": live.cwd,
        "iterm_session_id": tab_id,
        "tab": tab,
        "pane": pane,
        "pid": live.pid,
        "tty": terminal.pid_tty(live.pid, table) or "",
        # the incarnation every later pane mutation is checked against (B10d)
        "process_start": deps.pid_start(live.pid) if live.pid else "",
        "raw_status": live.raw_status,
        "state": ST_REFUSED if refusal else ST_PENDING,
        "reason": refusal or note,
        "attempts": 0,
        "history": [],
    }


def inventory(deps: ParkDeps, bridge: BridgeDeps, only: Sequence[str] = ()) -> list[dict[str, Any]]:
    """A park request per live interactive Claude session (``only`` restricts by session id).

    Every entry keeps the pane UUID it resolved to, even when two entries name the same pane
    (a nested Claude, two registry rows): nothing is deduped here — each pane mutation
    proves the pane's current owner at that moment instead (tp#3247 B10d)."""
    wanted = set(only)
    table = bridge.ps_table()
    return [
        _entry(deps, bridge, live, table)
        for live in sorted(bridge.discover(), key=lambda s: s.session_id)
        if interactive_claude(live) and (not wanted or live.session_id in wanted)
    ]


#: The reason an ``idle_skipped`` entry carries.
IDLE_REASON = "not running (idle, nothing in flight): not parked, not relaunched"
#: The same in a ``reopen_idle`` manifest.
REOPEN_REASON = "not running (idle, nothing in flight): not parked, reopened after a restart"


def _mark_conversation(deps: ParkDeps, entry: dict[str, Any]) -> None:
    """Mark a reopenable idle candidate that has no transcript of its own."""
    found = deps.conversation(entry)
    if found == NEVER_PROMPTED:
        entry[NEVER_PROMPTED] = True
    elif found:
        entry[CONVERSATION_MISSING] = found


def _drop_marks(entry: dict[str, Any]) -> None:
    for key in (NEVER_PROMPTED, CONVERSATION_MISSING):
        entry.pop(key, None)


def skip_idle(
    deps: ParkDeps, entries: list[dict[str, Any]], at: str, *, reopen: bool = False
) -> None:
    """tp#3247 A3 (2026-12-12): a session that is not RUNNING at the inventory stays
    as it is — ``idle_skipped``: never asked (a park request would re-warm a cold cache with
    its whole context), never closed, no transfer, not relaunched after the restart.

    RUNNING (:func:`_default_activity`) = not proven idle (:func:`mid_turn`: a permission
    prompt, ``blocked``, a missing or unknown status or an unreadable registry entry
    included), or anything in flight but the session's own pure waits (background task,
    subagent, unknown); without *reopen* its ``tp wake-wait`` doorbell counts too. Only
    ``pending`` entries with a live pid are judged; ``refused`` ones keep their refusal. The
    reason is kept as ``activity``.

    *reopen* (a ``reopen_idle`` manifest): the entry also records what its reopening needs,
    and a missing transcript alone no longer counts as running (:func:`_mark_conversation`).
    """
    for entry in entries:
        if entry["state"] != ST_PENDING or not entry.get("pid"):
            continue
        if reopen:
            _mark_conversation(deps, entry)
        why = deps.activity(entry if reopen else {**entry, DOORBELL_RUNS: True})
        if why:
            entry["activity"] = why
            _drop_marks(entry)
            continue
        reason = IDLE_REASON
        if reopen:
            reason = REOPEN_REASON
            entry["launch_profile"] = deps.launch_profile(str(entry["session_id"]))
            entry["idle_at"] = deps.now().isoformat(timespec="milliseconds")
        entry["state"] = ST_IDLE_SKIPPED
        entry["reason"] = reason
        entry.setdefault("history", []).append(
            {"state": ST_IDLE_SKIPPED, "at": at, "reason": reason}
        )


def park_request(generation: str, path: Path, *, scoped: bool = False) -> str:
    """The park request (no control characters but newlines, well under 4000 chars);
    *scoped* (a ``-o`` park) says ``this session`` in place of ``every session``."""
    which = "this session" if scoped else "every session"
    return (
        f"[ccc reboot-park {generation}] A macOS update restart is coming; ccc is parking "
        f"{which}.\n"
        "1. Start no new work. Stop or wait for your subagents and background tasks.\n"
        "2. Fill the continue-session handoff template (`ccc continue-session template`) into "
        f"{path} — keep `<!-- ccc reboot-park {generation} -->` as its first line.\n"
        "3. You will come back as a NEW session started from that file, not resumed: put "
        "everything the successor needs into it.\n"
        "4. Then end your turn. ccc closes this tab once the handoff is stored."
    )


#: B3's name of the request text.
park_prompt = park_request


def handoff_ok(path: Path, generation: str) -> bool:
    """The handoff exists, is non-empty and names the generation."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(text.strip()) and generation in text


def _sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _json_doc(text: str) -> dict[str, Any]:
    """The last JSON object line of *text* (``{}`` when none)."""
    for line in reversed((text or "").strip().splitlines()):
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict):
            return doc
    return {}


def _tail(text: str, width: int = 300) -> str:
    lines = [ln.strip() for ln in (text or "").strip().splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[:width]


# --------------------------------------------------------------------------- #
# The state machine
# --------------------------------------------------------------------------- #
# pylint: disable-next=too-many-public-methods,too-many-instance-attributes  # one method per step
class Parker:
    """Drives one manifest's entries; every state change is saved before the next action."""

    def __init__(self, deps: ParkDeps, bridge: BridgeDeps, path: Path, data: dict[str, Any]):
        self.deps = deps
        self.bridge = bridge
        self.path = path
        self.data = data
        self.root = path.parent
        self.gen = str(data["generation"])
        self._until: float | None = None  # the end of the current tp budget (monotonic)
        #: tp#3247 B9b: called after every pass and once after the finish (the tick's
        #: headless ledger poll); it saves what it adds itself.
        self.on_pass: Callable[[Path, dict[str, Any]], None] | None = None
        #: tp#3247 B10a: iTerm does not answer Apple events: nothing typed, no SIGTERM.
        self.degraded = bool(data.get(ITERM_UNRESPONSIVE))

    # -- persistence ------------------------------------------------------- #
    def _stamp(self) -> str:
        return self.deps.now().isoformat(timespec="seconds")

    def save(self) -> None:
        self.data["updated_at"] = self._stamp()
        write_manifest(self.path, self.data)

    def set_state(self, entry: dict[str, Any], state: str, reason: str = "", **extra: Any) -> None:
        entry["state"] = state
        entry["reason"] = reason
        entry.update(extra)
        entry.setdefault("history", []).append(
            {"state": state, "at": self._stamp(), "reason": reason}
        )
        self.save()

    def note(self, entry: dict[str, Any], reason: str) -> None:
        """Record why the entry did not move this pass (durable, state unchanged)."""
        if entry.get("reason") != reason:
            entry["reason"] = reason
            self.save()

    def hard(self, entry: dict[str, Any], reason: str) -> None:
        """Leave the session running as ``hard``; its clean transfer is revoked — unless
        the deadline kept it (``exit_unconfirmed``, tp#3247 B10b)."""
        self.set_state(entry, ST_HARD, reason, hard_reason=reason)
        if not entry.get(EXIT_UNCONFIRMED):
            self._revoke(entry, reason)

    # -- helpers ----------------------------------------------------------- #
    def handoff(self, entry: dict[str, Any]) -> Path:
        return handoff_path(self.root, self.gen, str(entry["session_id"]))

    def _transcript_stamp(self, entry: dict[str, Any]) -> list[int] | None:
        """The transcript identity ``[inode, mtime_ns, size]`` (``None`` = unreadable)."""
        return transcript_stamp(self.bridge, entry)

    @staticmethod
    def _never_bound(entry: dict[str, Any]) -> bool:
        """No pane or pid was ever bound to the entry (its ``no_tab`` proves nothing)."""
        return not entry.get("iterm_session_id") or not entry.get("pid")

    def _transient(self, entry: dict[str, Any], code: str) -> bool:
        """*code* proves no change: retried next pass, never ``hard`` (tp#3247 B10b:
        ``no_tab`` of a never-bound entry too)."""
        return code in _TRANSIENT_CODES or (code == "no_tab" and self._never_bound(entry))

    def _identity(self, entry: dict[str, Any]) -> tuple[str, str]:
        """``(status, raw status)`` from registry and process identity alone (tp#3247 B10b;
        raises :class:`BridgeError`): the session's live registry row with the recorded pid
        and account, and the recorded process incarnation. No terminal is read."""
        from . import bridge_target
        from .adapters.claude_agents import contract_status

        sid, pid = str(entry["session_id"]), int(entry.get("pid") or 0)
        if pid <= 0:
            raise BridgeError("no_pid", "no process is known for the session")
        live = bridge_target.require_live(self.bridge, sid)
        if live.pid != pid:
            raise BridgeError("pid_changed", f"registry pid {live.pid} != {pid}")
        if live.config_dir != entry["config_dir"]:
            raise BridgeError("account_changed", "the session's account changed")
        start = self.deps.pid_start(pid)
        if not start:
            raise BridgeError("ps_unreadable", f"the start time of pid {pid} is unreadable")
        if not entry.get("process_start"):
            entry["process_start"] = start
            self.save()
        elif start != entry["process_start"]:
            raise BridgeError(
                "incarnation_changed", f"pid {pid} is another process incarnation now"
            )
        raw = str(live.raw_status or "")
        return contract_status(raw), raw or "unknown"

    def _target(self, entry: dict[str, Any], step: str = "") -> Any:
        """Fresh revalidation of the inventoried identity (raises :class:`BridgeError`),
        the session proven the pane's one current owner (:meth:`_prove_owner`)."""
        from . import bridge_target

        if not entry.get("iterm_session_id") or not entry.get("pid"):
            raise BridgeError("no_tab", "no iTerm tab is known for the session")
        sid = str(entry["session_id"])
        target = bridge_target.revalidate(self.bridge, sid, str(entry["iterm_session_id"]))
        if target.live.pid != entry["pid"]:
            raise BridgeError("pid_changed", f"registry pid {target.live.pid} != {entry['pid']}")
        if entry.get("tty") and target.tty != entry["tty"]:
            raise BridgeError("tty_changed", f"tty {target.tty} != {entry['tty']}")
        if target.live.config_dir != entry["config_dir"]:
            raise BridgeError("account_changed", "the session's account changed")
        self._prove_owner(entry, step)
        return target

    # -- the pane's proven owner (tp#3247 B10d) ----------------------------- #
    def _untouched(self, entry: dict[str, Any], step: str, why: str) -> None:
        """Record the session's coverage outcome: its pane was left untouched at *step*."""
        cov = {"outcome": COVERAGE_PANE_UNTOUCHED, "step": step, "reason": why[:300]}
        have = entry.get("coverage") or {}
        if {k: have.get(k) for k in cov} != cov:
            entry["coverage"] = {**cov, "at": self._stamp()}
            self.save()

    def _covered(self, entry: dict[str, Any], step: str) -> None:
        """*step* went through after all: drop its stale untouched outcome."""
        if (entry.get("coverage") or {}).get("step") == step:
            entry.pop("coverage", None)
            self.save()

    def _prove_owner(self, entry: dict[str, Any], step: str) -> None:
        """A fresh pane read, ``ps`` table and registry prove the entry's session the pane's
        ONE current owner (:func:`pane_owner`: nearest registered process on the foreground
        ancestry) in the incarnation the inventory recorded; else :class:`BridgeError`, the
        pane is left untouched and the session's coverage outcome recorded."""
        from . import snapshot

        sid, pid = str(entry["session_id"]), int(entry["pid"])
        table = self.bridge.ps_table()
        if snapshot.ps_timed_out(table):
            raise BridgeError("ps_unreadable", "the process table could not be read in time")
        owner, code, why = self._owner(str(entry["iterm_session_id"]), sid, pid, table)
        if owner is not None and (owner.session_id != sid or owner.pid != pid):
            code = OWNER_OTHER
            why = f"the pane's foreground belongs to session {owner.session_id} (pid {owner.pid})"
        if code:
            self._untouched(entry, step, f"{code}: {why}")
            raise BridgeError(code, why)
        start = self.deps.pid_start(pid)
        if not start:
            raise BridgeError("ps_unreadable", f"the start time of pid {pid} is unreadable")
        if not entry.get("process_start"):  # a manifest written before B10d: bind it now
            entry["process_start"] = start
            self.save()
        elif start != entry["process_start"]:
            why = f"pid {pid} is another process incarnation than at the inventory"
            self._untouched(entry, step, f"incarnation_changed: {why}")
            raise BridgeError("incarnation_changed", why)
        self._covered(entry, step)

    def _owner(
        self, tab: str, sid: str, pid: int, table: dict[int, Any], lives: Any = None
    ) -> tuple[LiveSession | None, str, str]:
        """:func:`pane_owner` of an iTerm *tab*; for a tty tab (tp#3467 B9a) :func:`tty_owner`
        plus the B6 registry identity: the session's recorded claude incarnation (pid, start
        time, tty) must still be *pid* on that tty (:func:`termfocus.check_incarnation`)."""
        from . import bridge_target

        fresh = list(self.bridge.discover()) if lives is None else lives
        ref = bridge_target.parse_tty_tab(tab)
        if ref is None:
            return pane_owner(self.bridge.tab_vars(tab), table, fresh)
        owner, code, why = tty_owner(ref[1], table, fresh)
        if owner is None or owner.session_id != sid or owner.pid != pid:
            return owner, code, why
        with self.bridge.store() as store:
            row = store.get(sid)
        check = self.bridge.incarnation(row, table, pid) if row is not None else None
        if check is None or not check.ok or check.tty != ref[1]:
            reason = check.reason if check is not None else "no registry row"
            return None, OWNER_AMBIGUOUS, f"the terminal registry does not hold: {reason}"
        return owner, "", ""

    def _waits_proof(self, entry: dict[str, Any], target: Any) -> Callable[[], str]:
        """:func:`only_waits` for *entry* with the registry status *target* just showed."""
        return only_waits(self.deps.activity, {**entry, "raw_status": target.raw_status})

    def _quiet_box(self, entry: dict[str, Any], target: Any, waits_only: Callable[[], str]) -> None:
        """Nobody typing into the tab and a provably empty composer (raises BridgeError). A
        ``shell`` session on a tty tab is read only while *waits_only* holds."""
        from . import bridge_target

        tab = str(entry["iterm_session_id"])
        bridge_target.guard_user_active(self.bridge, tab)
        bridge_target.guard_input_empty(
            self.bridge, tab, target.live, False, strict=True, waits_only=waits_only
        )

    def _still_waits(
        self, entry: dict[str, Any], target: Any, waits_only: Callable[[], str]
    ) -> str:
        """The last check of a ``shell`` session before its SIGTERM (``""`` = go): it still
        only waits and nobody began to type while that was read."""
        from . import bridge_target

        if not _is_shell(target.raw_status):
            return ""
        why = waits_only()
        if why:
            return f"not idle ({target.raw_status} ({why}))"
        try:
            bridge_target.guard_user_active(self.bridge, str(entry["iterm_session_id"]))
        except BridgeError as exc:
            return exc.code
        return ""

    def _revoke(self, entry: dict[str, Any], why: str) -> None:
        """Abort the entry's clean transfer (reservations released); idempotent."""
        if not entry.get("transfer_id"):
            self._adopt_lost(entry)  # a prepare whose reply was lost: abort it all the same
        tid = str(entry.get("transfer_id") or "")
        if not tid or entry.get("transfer_revoked"):
            return
        code, out, err = self.deps.ccc(
            ["abort", tid, "-r", f"reboot-park {self.gen}: {why}"[:200], "-j"]
        )
        if code == 0:
            entry["transfer_revoked"] = True
            entry.pop("revoke_error", None)
        else:
            entry["revoke_error"] = _tail(err) or _json_doc(out).get("message") or f"exit {code}"
        self.save()

    # -- tp's reboot reservation (tp#3247 B5i) ------------------------------ #
    def _budget(self) -> float:
        """Seconds left for one tp call (the park deadline, then the finish budget)."""
        if self._until is None:
            return FINISH_BUDGET_SEC
        return self._until - self.deps.monotonic()

    def _lost_prepare(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """The transfer stored under the entry's preparation key when the ``start`` reply
        was lost — only with the entry's source and this generation."""
        key = str(entry.get("prep_key") or "")
        if not key:
            return None
        try:
            doc = self.deps.reservations.lookup_key(key)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return None  # an unreadable store: the next pass looks again
        if doc is None:
            return None
        if doc.get("source_session") != entry["session_id"] or doc.get("park_generation") != (
            self.gen
        ):
            self.note(entry, f"prep_key {key} names another source or generation")
            return None
        return doc

    def _adopt_lost(self, entry: dict[str, Any]) -> bool:
        """Record a lost prepare's transfer on the entry (state unchanged); True if found."""
        doc = self._lost_prepare(entry)
        if doc is None:
            return False
        entry.update(
            transfer_id=str(doc["transfer"]),
            target_session=str(doc.get("target_session") or ""),
            payload_digest=str(doc.get("prompt_sha256") or ""),
            prepare_recovered=True,
        )
        self.save()
        return True

    def _protect(self, entry: dict[str, Any]) -> bool:
        """The clean transfer's reservation confirmed (reserving it when it is not)."""
        tid = str(entry.get("transfer_id") or "")
        if not tid:
            return False
        res = self.deps.reservations
        have = res.confirmed(tid)
        if have is not None:
            if (entry.get("reservation") or {}).get("state") != have.state:
                entry["reservation"] = {
                    "transfer": tid,
                    "state": have.state,
                    "at": have.reserved_at,
                    "expires": have.expires,
                }
                self.save()
            return True
        outcome = res.reserve(
            transfer=tid,
            source=str(entry["session_id"]),
            target=str(entry.get("target_session") or ""),
            generation=self.gen,
            role="clean",
            budget=self._budget(),
        )
        entry["reservation"] = {"transfer": tid, **outcome.to_dict()}
        self.save()
        return outcome.ok

    def _ack_protected(self, entry: dict[str, Any]) -> bool:
        """The acknowledgment names THIS transfer's reservation, confirmed and unexpired."""
        tid = str(entry.get("transfer_id") or "")
        ack = entry.get("ack") or {}
        return (
            bool(tid)
            and ack.get("reservation_transfer") == tid
            and self.deps.reservations.confirmed(tid) is not None
        )

    def _salvage_missing(self, entry: dict[str, Any], state: str, why: str) -> None:
        entry["salvage_reservation"] = {"state": state, "error": why}
        entry["reservation_missing"] = True
        entry["degraded"] = True
        self.save()

    def _protect_salvage(self, entry: dict[str, Any]) -> None:
        """The salvage transfer's reservation — only once the clean one's release is
        confirmed (tp keeps ONE per source; a second reserve would overwrite it)."""
        stid = str(entry.get("salvage_transfer") or "")
        if not stid:
            return
        res = self.deps.reservations
        if res.confirmed(stid) is not None:
            entry.pop("reservation_missing", None)
            return
        clean = str(entry.get("transfer_id") or "")
        intent = res.get(clean) if clean else None
        if intent is not None:
            if intent.release_state in ("", "pending"):
                res.release(clean, budget=self._budget())
                intent = res.get(clean) or intent
            owner = intent.release_owner
            if intent.release_state == "foreign" and owner != stid:
                self._salvage_missing(
                    entry,
                    "owner_kept",
                    f"tp keeps {entry['session_id'][:8]}'s reservation "
                    f"for transfer {owner}; never overwritten",
                )
                return
            if intent.release_state not in ("released", "none", "foreign"):
                why = intent.release_error or "not confirmed yet"
                self._salvage_missing(entry, "pending", f"clean release pending: {why}")
                return
        outcome = res.reserve(
            transfer=stid,
            source=str(entry["session_id"]),
            target=str(entry.get("salvage_target") or ""),
            generation=self.gen,
            role="salvage",
            budget=self._budget(),
        )
        entry["salvage_reservation"] = {"transfer": stid, **outcome.to_dict()}
        if outcome.ok:
            entry.pop("reservation_missing", None)
            self.save()
        else:
            self._salvage_missing(entry, outcome.state, outcome.error)

    # -- late arrivals ------------------------------------------------------ #
    def rescan(self) -> int:
        """Add a park request for every session the registry or the ``SessionStart`` hook
        shows that the manifest does not hold yet; fill enrolled entries the registry now
        lists. Returns how many entries were added."""
        entries = self.data["entries"]
        known = {str(e["session_id"]): e for e in entries}
        try:
            lives = {s.session_id: s for s in self.bridge.discover() if interactive_claude(s)}
            table = self.bridge.ps_table() if lives else {}
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return 0  # an unreadable registry: the next pass tries again
        added = self._woken(known, lives)
        for sid in sorted(lives):
            if not in_scope(self.data, sid):
                continue
            entry = known.get(sid)
            if entry is None:
                fresh = _entry(self.deps, self.bridge, lives[sid], table)
                fresh["late"] = True
                self._judge_late(fresh)
                entries.append(fresh)
                known[sid] = fresh
                added += 1
            elif entry.get("enrolled") and not entry.get("pid") and entry["state"] == ST_PENDING:
                fresh = _entry(self.deps, self.bridge, lives[sid], table)
                for key in ("history", "attempts"):
                    fresh[key] = entry.get(key, fresh[key])
                entry.update(fresh)
                entry["enrolled"] = True
                self._judge_late(entry)
                self.save()
        added += self._enrolled(known)
        if added:
            self.save()
        self._recover_terminal()
        return added

    def _judge_late(self, entry: dict[str, Any]) -> None:
        """``reopen_idle``: a session found after the inventory is judged like the first ones
        (one the Stop hook already asked is working)."""
        if self.data.get(REOPEN_IDLE) and not claim_owner(
            self.root, self.gen, str(entry["session_id"])
        ):
            skip_idle(self.deps, [entry], self._stamp(), reopen=True)

    # -- terminal recovery (tp#3247 B10b) ------------------------------------ #
    def _recover_terminal(self) -> None:
        """While the snapshot failed (or an entry's typing is paused): retake it once, bounded;
        on success clear the error and the pauses and bind the unbound running entries."""
        running = [e for e in self.data["entries"] if e["state"] in RUNNING_STATES]
        paused = [e for e in running if e.get(TYPING_PAUSED)]
        if not running or not (self.data.get("snapshot_error") or paused):
            return
        name, error = bounded_snapshot(self.deps.snapshot)
        if error:
            last = self.data.get("snapshot_retake") or {}
            self.data["snapshot_retake"] = {
                "ok": False,
                "attempts": int(last.get("attempts") or 0) + 1,
                "at": self._stamp(),
                "error": error,
            }
            self.save()
            return
        if self.data.get("snapshot_error"):
            self.data["snapshot_recovered"] = {
                "at": self._stamp(),
                "snapshot": name,
                "error": self.data["snapshot_error"],
            }
            self.data["snapshot"] = name
            self.data["snapshot_error"] = None
        self.data["snapshot_retake"] = {"ok": True, "at": self._stamp(), "snapshot": name}
        for entry in paused:
            entry.pop(TYPING_PAUSED, None)
        self.save()
        self._bind_unbound(running)

    def _bind_unbound(self, entries: list[dict[str, Any]]) -> None:
        """Bind pane, tty and pid to every entry that lacks one (fresh reads, B10d's rule)."""
        from . import snapshot

        unbound = [
            e for e in entries if not (e.get("iterm_session_id") and e.get("pid") and e.get("tty"))
        ]
        if not unbound:
            return
        try:
            lives = list(self.bridge.discover())
            table = self.bridge.ps_table()
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return  # the next successful retake binds them
        if snapshot.ps_timed_out(table):
            return
        for entry in unbound:
            self._bind(entry, lives, table)

    def _bind(  # pylint: disable=too-many-return-statements  # one per refusal
        self, entry: dict[str, Any], lives: list[LiveSession], table: Any
    ) -> None:
        """Bind the entry's pane only when the session is proven its one current owner."""
        from . import bridge_target, terminal

        sid = str(entry["session_id"])
        rows = [s for s in lives if s.session_id == sid and interactive_claude(s)]
        if len(rows) != 1:
            return
        live = rows[0]
        if entry.get("pid") and live.pid != entry["pid"]:
            self._untouched(entry, "bind", f"pid_changed: registry pid {live.pid}")
            return
        if entry.get("config_dir") and live.config_dir != entry["config_dir"]:
            return
        try:
            tab_id = str(entry.get("iterm_session_id") or "") or bridge_target.tab_for(
                self.bridge, live
            )
        except BridgeError as exc:
            by_hand = no_draft_read(self.bridge, "", exc)
            if by_hand and not entry.get(CLOSE_BY_HAND_KEY):
                entry[CLOSE_BY_HAND_KEY] = by_hand
                self.save()
            return
        by_hand = no_draft_read(self.bridge, tab_id)
        if by_hand:
            entry[CLOSE_BY_HAND_KEY] = by_hand
        owner, code, why = self._owner(tab_id, sid, live.pid, table, lives)
        if owner is None or owner.session_id != sid or owner.pid != live.pid:
            if owner is not None:
                code, why = OWNER_OTHER, f"the pane's foreground belongs to {owner.session_id}"
            self._untouched(entry, "bind", f"{code}: {why}")
            return
        start = self.deps.pid_start(live.pid)
        if not start:
            return
        if entry.get("process_start") and start != entry["process_start"]:
            self._untouched(entry, "bind", f"incarnation_changed: pid {live.pid}")
            return
        tab, pane = _tab_parts(tab_id)
        entry.update(
            iterm_session_id=tab_id,
            tab=tab,
            pane=pane,
            pid=live.pid,
            tty=terminal.pid_tty(live.pid, table) or "",
            process_start=start,
            terminal_bound_at=self._stamp(),
        )
        if (entry.get("coverage") or {}).get("step") == "bind":
            entry.pop("coverage", None)
        self.save()

    def _pause_typing(self, entry: dict[str, Any], code: str) -> None:
        """Stop typed retries after the first ``iterm_unreachable`` (until a snapshot works)."""
        if code == "iterm_unreachable" and not entry.get(TYPING_PAUSED):
            entry[TYPING_PAUSED] = {"code": code, "at": self._stamp()}
            self.save()

    def _woken(self, known: dict[str, dict[str, Any]], lives: dict[str, LiveSession]) -> int:
        """Promote every ``idle_skipped`` session that started working since the inventory
        (its Stop hook claimed the request at a turn boundary, or the registry shows it
        no longer proven idle by :func:`mid_turn`: ``busy``, ``shell``, ``waiting`` on a
        permission prompt or question, ``blocked``, or a missing or unknown status) back to
        ``pending``: it is parked like any running session. ``shell`` is judged like at the
        inventory (:meth:`_unsettled`: an ended turn and pure waits stay idle). A session the
        registry no longer lists is left alone. Returns how many were promoted."""
        woken = 0
        for sid, entry in known.items():
            if entry["state"] != ST_IDLE_SKIPPED:
                continue
            live = lives.get(sid)
            raw = str(live.raw_status or "") if live is not None else "idle"
            if claim_owner(self.root, self.gen, sid) == OWNER_STOP_HOOK:
                why = "woke: its turn ended during the park"
            elif busy := (
                self.deps.activity(
                    {
                        **entry,
                        "pid": live.pid,
                        "raw_status": raw,
                        DOORBELL_RUNS: not self.data.get(REOPEN_IDLE),
                    }
                )
                if live is not None and _is_shell(raw)
                else mid_turn(raw, lambda: None)
            ):
                why = f"woke: {busy}"
            else:
                continue
            _drop_marks(entry)
            self.set_state(entry, ST_PENDING, why, activity=why)
            woken += 1
        return woken

    def _enrolled(self, known: dict[str, dict[str, Any]]) -> int:
        """Entries for enrollment files of sessions the registry does not list yet."""
        folder = enroll_dir(self.root, self.gen)
        if not folder.is_dir():
            return 0
        added = 0
        for path in sorted(folder.glob("*.json")):
            sid = path.stem
            if sid in known or not _SID_RE.match(sid) or not in_scope(self.data, sid):
                continue
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            config_dir = str(doc.get("config_dir") or "")
            label, refusal = (
                self.deps.account_label(config_dir)
                if config_dir
                else ("", "unknown_account: the session's account directory is unknown")
            )
            entry = {
                "session_id": sid,
                "config_dir": config_dir,
                "account": label,
                "no_codex": False,
                "cwd": str(doc.get("cwd") or ""),
                "iterm_session_id": "",
                "tab": "",
                "pane": "",
                "pid": 0,
                "tty": "",
                "raw_status": "",
                "state": ST_PENDING,
                "reason": "enrolled_not_listed",
                "attempts": 0,
                "history": [],
                "enrolled": True,
                "late": True,
                "account_problem": refusal,
            }
            self.data["entries"].append(entry)
            known[sid] = entry
            added += 1
        return added

    # -- steps ------------------------------------------------------------- #
    def step(self, entry: dict[str, Any]) -> None:
        """Advance *entry* as far as it can go in this pass."""
        if entry["state"] == ST_PENDING and self._by_hand(entry):
            return
        if entry["state"] == ST_PENDING:
            self._ask(entry)
        if entry["state"] == ST_ASKED:
            self._check_handoff(entry)
        if entry["state"] == ST_HANDOFF_VALID:
            self._prepare(entry)
        if entry["state"] == ST_TRANSFER_DEFERRED:
            self._protect(entry)  # every pass while unconfirmed, not only after _prepare
        if (
            entry["state"] == ST_TRANSFER_DEFERRED
            and self._unproven(entry)
            and self._exited_unsignalled(entry)
        ):
            return
        if entry["state"] == ST_TRANSFER_DEFERRED:
            self._intend_close(entry)
        if entry["state"] == ST_CLOSE_INTENT:
            self._terminate(entry)
        if entry["state"] == ST_EXITED and not entry.get("pane_kept"):
            self._close_pane(entry)

    def _unsettled(self, entry: dict[str, Any], status: str, raw: str) -> str:
        """Why the session is not idle now (``""`` = it is): its §6 *status*, but a ``shell``
        registry status is judged by :func:`_default_activity` — idle when the turn ended and
        only the session's own pure waits run in the background."""
        if status == "idle":
            return ""
        if not _is_shell(raw):
            return raw
        why = self.deps.activity({**entry, "raw_status": raw})
        return f"{raw} ({why})" if why else ""

    def _by_hand(self, entry: dict[str, Any]) -> bool:
        """Refuse a pending session without a draft read (tp#3467 B9a, Q7 a): ``refused``,
        reason ``close by hand: …`` — never asked, never signalled, its tab never closed.
        A request the Stop hook already claimed goes on (that channel asked it)."""
        why = str(entry.get(CLOSE_BY_HAND_KEY) or "")
        sid = str(entry["session_id"])
        if not why or claim_owner(self.root, self.gen, sid) == OWNER_STOP_HOOK:
            return False
        self.set_state(entry, ST_REFUSED, f"{CLOSE_BY_HAND}: {why}"[:300])
        return True

    def _ask(  # pylint: disable=too-many-return-statements,too-many-branches  # one per refusal
        self, entry: dict[str, Any]
    ) -> None:
        sid = str(entry["session_id"])
        owner = claim_owner(self.root, self.gen, sid)
        if owner == OWNER_STOP_HOOK:
            self.set_state(entry, ST_ASKED, "", via=OWNER_STOP_HOOK)
            return
        if handoff_ok(self.handoff(entry), self.gen):
            # Asked by an interrupted run that did not get to record it.
            self.set_state(entry, ST_ASKED, "handoff_already_written")
            return
        if self.degraded:
            # No claim taken: the Stop hook still asks the session at its turn boundary.
            self.note(entry, f"{ITERM_UNRESPONSIVE}: nothing typed")
            return
        if entry.get(TYPING_PAUSED):
            # B10b: no typed retry until a later pass's snapshot succeeds (Stop hook still asks).
            self.note(entry, "iterm_unreachable: typing paused until a snapshot succeeds")
            return
        try:
            target = self._target(entry, "ask")
        except BridgeError as exc:
            if exc.code in _GONE_CODES:
                self.hard(entry, f"{exc.code} before the park request")
            else:
                self._pause_typing(entry, exc.code)
                self.note(entry, exc.code)
            return
        busy = self._unsettled(entry, target.status, target.raw_status)
        if busy:
            # A busy session is asked by its Stop hook at the next turn boundary.
            self.note(entry, f"busy:{busy}")
            return
        if owner != OWNER_PARK and not take_claim(
            self.root, self.gen, sid, OWNER_PARK, self._stamp()
        ):
            if claim_owner(self.root, self.gen, sid) == OWNER_STOP_HOOK:
                self.set_state(entry, ST_ASKED, "", via=OWNER_STOP_HOOK)
            return
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        self.save()
        try:
            data = self.deps.send(
                self.bridge,
                sid,
                park_request(self.gen, self.handoff(entry), scoped=_scoped(self.data)),
                self._waits_proof(entry, target),
            )
        except BridgeError as exc:
            if exc.code in _TYPED_CODES:
                self.set_state(entry, ST_ASKED, exc.code, via=OWNER_PARK)
            elif exc.code in _GONE_CODES:
                self.hard(entry, f"{exc.code} before the park request")
            else:
                drop_claim(self.root, self.gen, sid)  # nothing typed: the Stop hook may ask
                self._pause_typing(entry, exc.code)
                self.note(entry, exc.code)
            return
        self.set_state(entry, ST_ASKED, "", via=OWNER_PARK, delivery_id=data.get("delivery_id"))

    def _check_handoff(self, entry: dict[str, Any]) -> None:
        path = self.handoff(entry)
        if handoff_ok(path, self.gen):
            self.set_state(
                entry, ST_HANDOFF_VALID, "", handoff=str(path), handoff_sha256=_sha256(path)
            )
        else:
            self.note(entry, "waiting_for_handoff")

    def _prepare(  # pylint: disable=too-many-return-statements  # one per refusal
        self, entry: dict[str, Any]
    ) -> None:
        """Store the handoff as a deferred transfer (idempotent by the preparation key)."""
        sid = str(entry["session_id"])
        if not entry.get("account"):
            self.note(entry, entry.get("account_problem") or "no_account_label")
            return
        if not entry.get("prep_key"):
            entry["prep_key"] = f"{self.gen}:{sid}"
            self.save()  # durable BEFORE the call: a retry repeats the same key
        lost = self._lost_prepare(entry)
        if lost is not None and lost.get("state") in ("deferred", "authorized"):
            # an earlier call stored it but its reply was lost (B5i)
            self.set_state(
                entry,
                ST_TRANSFER_DEFERRED,
                "prepare recovered by its key",
                transfer_id=str(lost["transfer"]),
                target_session=str(lost.get("target_session") or ""),
                payload_digest=str(lost.get("prompt_sha256") or ""),
                prepare_recovered=True,
            )
            return
        via = ""
        try:
            target = self._target(entry)
            status, raw = target.status, target.raw_status
        except BridgeError as exc:
            if exc.code in _GONE_CODES:
                self.hard(entry, f"{exc.code} after the handoff")
                return
            if exc.code not in _NO_TERMINAL_CODES:
                self.note(entry, exc.code)
                return
            try:  # B10b: no terminal proof — registry and process identity alone
                status, raw = self._identity(entry)
            except BridgeError as again:
                if again.code in _GONE_CODES:
                    self.hard(entry, f"{again.code} after the handoff")
                else:
                    self.note(entry, f"{exc.code}; {again.code}")
                return
            via = "registry"
        busy = self._unsettled(entry, status, raw)
        if busy:
            self.note(entry, f"not_idle:{busy}")
            return
        argv = ["start", "-X", "-s", sid, "-A", str(entry["account"]), "-L"]
        argv += ["-K", str(entry["prep_key"]), "-f", str(self.handoff(entry)), "-j"]
        code, out, err = self.deps.ccc(argv)
        doc = _json_doc(out)
        if code == 0 and doc.get("transfer") and doc.get("state") == "deferred":
            self.set_state(
                entry,
                ST_TRANSFER_DEFERRED,
                "",
                transfer_id=str(doc["transfer"]),
                target_session=str(doc.get("target_session") or ""),
                payload_digest=str(doc.get("prompt_sha256") or ""),
                **({"prepared_via": via} if via else {}),
            )
            return
        why = _tail(err) or str(doc.get("failure") or doc.get("error") or f"exit {code}")
        if code == 1 and any(
            line.startswith(REFUSAL_LINE) for line in (err or "").splitlines()
        ):  # tp#3484: a relay burst refusal is final, never retried or salvaged
            self.set_state(entry, ST_REFUSED, f"relay_burst: {why}")
            return
        self.note(entry, f"transfer_refused: {why}")

    def _intend_close(self, entry: dict[str, Any]) -> None:
        """The acknowledgment: generation, incarnation, payload digest, transcript stamp
        and the confirmed reboot reservation's transfer (B5i: none = no close)."""
        tid = str(entry.get("transfer_id") or "")
        have = self.deps.reservations.confirmed(tid)
        if have is None:
            why = (entry.get("reservation") or {}).get("error") or "not confirmed"
            self.note(entry, f"reservation_unconfirmed: {why}"[:300])
            return
        try:
            target = self._target(entry, "close_intent")
            busy = self._unsettled(entry, target.status, target.raw_status)
            if busy:
                self.note(entry, f"not_idle:{busy}")
                return
            self._quiet_box(entry, target, self._waits_proof(entry, target))
        except BridgeError as exc:
            if exc.code in _GONE_CODES:
                self.hard(entry, f"{exc.code} after the transfer")
            elif exc.code in _NO_TERMINAL_CODES:
                self._ack_unproven(entry, exc.code, tid, have.expires)
            else:
                if exc.code in _DRAFT_CODES:
                    self._void_unproven(entry, exc.code)
                self.note(entry, exc.code)
            return
        ack = self._ack_doc(entry, tid, have.expires)
        if ack is not None:
            self.set_state(entry, ST_CLOSE_INTENT, "", ack=ack)

    def _ack_doc(self, entry: dict[str, Any], tid: str, expires: str) -> dict[str, Any] | None:
        """The acknowledgment's binding (``None`` = not now; the reason is noted)."""
        pid = int(entry["pid"])
        start = self.deps.pid_start(pid)
        if not start:
            self.note(entry, "process_start_unreadable")
            return None
        stamp = self._transcript_stamp(entry)
        if stamp is None:
            self.note(entry, "transcript_unreadable")
            return None
        busy = self.deps.inflight(entry)
        if busy:
            self.note(entry, "in_flight: " + "; ".join(busy)[:200])
            return None
        return {
            "generation": self.gen,
            "session_id": str(entry["session_id"]),
            "pid": pid,
            "process_start": start,
            "payload_digest": str(entry.get("payload_digest") or ""),
            "transcript_stamp": stamp,
            "reservation_transfer": tid,
            "reservation_expires": expires,
        }

    @staticmethod
    def _unproven(entry: dict[str, Any]) -> bool:
        """The entry holds an acknowledgment taken without terminal proof (B10b)."""
        ack = entry.get("ack")
        return isinstance(ack, dict) and ack.get("terminal_proof") is False

    def _ack_unproven(self, entry: dict[str, Any], code: str, tid: str, expires: str) -> None:
        """tp#3247 B10b: no terminal proof — acknowledge from registry and process identity
        alone, ONCE (never refreshed: a later transcript change shows work after it). Such an
        acknowledgment never leads to a SIGTERM; the entry stays ``transfer_deferred``."""
        why = f"{code}: acknowledged without terminal proof, never signalled"
        if self._unproven(entry):
            self.note(entry, why)
            return
        if entry.get("ack_voided"):
            self.note(entry, f"{code}: a draft was seen after the handoff, no acknowledgment")
            return
        try:
            status, raw = self._identity(entry)
        except BridgeError as exc:
            if exc.code in _GONE_CODES:
                self.hard(entry, f"{exc.code} after the transfer")
            else:
                self.note(entry, f"{code}; {exc.code}")
            return
        busy = self._unsettled(entry, status, raw)
        if busy:
            self.note(entry, f"not_idle:{busy}")
            return
        ack = self._ack_doc(entry, tid, expires)
        if ack is None:
            return
        entry["ack"] = {**ack, "terminal_proof": False}
        entry["reason"] = why
        self.save()

    def _void_unproven(self, entry: dict[str, Any], code: str) -> None:
        """A draft or a typing user after the handoff: no acknowledgment without terminal
        proof stands (or is taken later)."""
        if self._unproven(entry):
            entry.pop("ack", None)
        if not entry.get("ack_voided"):
            entry["ack_voided"] = {"code": code, "at": self._stamp()}
            self.save()

    def _exited_unsignalled(self, entry: dict[str, Any]) -> bool:
        """An unproven acknowledgment's session ended by itself (never signalled): a clean
        exit only with the confirmed reservation and an unmoved transcript. True once the
        entry moved (``exited`` or ``hard``)."""
        ack = entry["ack"]
        if not self._gone(int(ack["pid"]), str(ack["process_start"])):
            return False
        if not self._ack_protected(entry):
            self.hard(entry, "exited without a confirmed reboot reservation (not clean)")
        elif self._transcript_stamp(entry) != ack["transcript_stamp"]:
            self.hard(entry, "exited after a transcript change (not a clean park)")
        else:
            self.set_state(
                entry,
                ST_EXITED,
                "exited by itself, never signalled",
                exit_receipt=self._receipt(entry),
            )
        return True

    def _receipt(self, entry: dict[str, Any]) -> dict[str, Any]:
        ack = entry["ack"]
        return {
            "generation": self.gen,
            "source_session": str(entry["session_id"]),
            "pid": int(ack["pid"]),
            "process_start": str(ack["process_start"]),
            "payload_digest": str(ack["payload_digest"]),
        }

    def _close_refusal(  # pylint: disable=too-many-return-statements  # one per refusal
        self, entry: dict[str, Any]
    ) -> str:
        """Why the acknowledged session may NOT be signalled now (``""`` = it may).

        A ``transient:`` prefix = nothing proves a change (retried next pass)."""
        ack = entry["ack"]
        try:
            target = self._target(entry, "sigterm")
            busy = self._unsettled(entry, target.status, target.raw_status)
            if busy:
                return f"not idle ({busy})"
            waits_only = self._waits_proof(entry, target)
            self._quiet_box(entry, target, waits_only)
        except BridgeError as exc:
            if exc.code == "incarnation_changed":
                return "process incarnation changed (pid reused)"
            return f"transient:{exc.code}" if self._transient(entry, exc.code) else exc.code
        if self.deps.pid_start(int(ack["pid"])) != ack["process_start"]:
            return "process incarnation changed (pid reused)"
        if self._transcript_stamp(entry) != ack["transcript_stamp"]:
            return "transcript changed after the acknowledgment"
        work = self.deps.inflight(entry)
        if work:
            return "work in flight: " + "; ".join(work)[:200]
        return self._still_waits(entry, target, waits_only)

    def _gone(self, pid: int, start: str) -> bool:
        """The acknowledged incarnation is gone (pid gone, or now another process)."""
        if not self.deps.pid_alive(pid):
            return True
        now_start = self.deps.pid_start(pid)
        return bool(now_start) and now_start != start

    def _terminate(  # pylint: disable=too-many-return-statements,too-many-branches  # one per refusal
        self, entry: dict[str, Any]
    ) -> None:
        ack = entry["ack"]
        pid, start = int(ack["pid"]), str(ack["process_start"])
        tid = str(entry.get("transfer_id") or "")
        if not self.deps.pid_alive(pid):
            # Gone already (an interrupted run signalled it, or it ended by itself): a clean
            # exit only with the confirmed reservation and an unmoved transcript.
            if not self._ack_protected(entry):
                self.hard(entry, "exited without a confirmed reboot reservation (not clean)")
                return
            if self._transcript_stamp(entry) != ack["transcript_stamp"]:
                self.hard(entry, "exited after a transcript change (not a clean park)")
                return
            self.set_state(entry, ST_EXITED, "", exit_receipt=self._receipt(entry))
            return
        if self.degraded:
            self.note(entry, f"{ITERM_UNRESPONSIVE}: no SIGTERM")
            return
        if not self._ack_protected(entry):
            # A pre-wiring acknowledgment (or a lapsed confirmation): protection first.
            if not self._protect(entry):
                why = (entry.get("reservation") or {}).get("error") or "not confirmed"
                self.note(entry, f"reservation_unconfirmed: {why}"[:300])
                return
            have = self.deps.reservations.confirmed(tid)
            ack["reservation_transfer"] = tid
            ack["reservation_expires"] = have.expires if have is not None else ""
            self.save()
        refusal = self._close_refusal(entry)
        if refusal.startswith("transient:"):
            self.note(entry, refusal)
            return
        if refusal:
            self.hard(entry, f"revalidation: {refusal}")
            return
        denied = False
        with self.deps.reservations.signal_guard(tid) as problem:
            if not problem and self._transcript_stamp(entry) != ack["transcript_stamp"]:
                # taking the lock may have waited: a wait that ended meanwhile started a turn
                problem = "transcript changed after the acknowledgment"
            if not problem:  # the store's write lock: no abort between check and signal
                try:
                    self.deps.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    denied = True
        if problem:
            self.hard(entry, f"before the SIGTERM: {problem}")
            return
        if denied:
            self.hard(entry, "SIGTERM not permitted")
            return
        waited = self.deps.monotonic() + EXIT_WAIT_SEC
        while not self._gone(pid, start) and self.deps.monotonic() < waited:
            self.deps.sleep(0.5)
        if not self._gone(pid, start):
            self.note(entry, "sigterm_sent_still_running")
            return
        self.set_state(entry, ST_EXITED, "", exit_receipt=self._receipt(entry))

    def _incarnation_runs(self, entry: dict[str, Any]) -> bool:
        """The session's own process incarnation (or an unreadable one) still runs."""
        pid = int(entry.get("pid") or 0)
        if pid <= 0 or not self.deps.pid_alive(pid):
            return False
        start = str(
            (entry.get("ack") or {}).get("process_start") or entry.get("process_start") or ""
        )
        now = self.deps.pid_start(pid)
        return not now or not start or now == start

    def _pane_owner_problem(  # pylint: disable=too-many-return-statements  # one per refusal
        self, entry: dict[str, Any]
    ) -> tuple[str, bool]:
        """``(problem, kept)``: why the exited session's pane may NOT be closed now (``""`` =
        it may). A close goes only to a pane proven still the session's by a fresh pane
        read: its own incarnation gone, the pane on its tty, no other registered session or
        ``claude`` on the foreground ancestry and none left on that tty (tp#3247 B10d).
        *kept*: positive evidence of another owner (the pane is kept for good); else the
        attribution is merely unproven now and a later pass may look again."""
        from . import bridge_target, snapshot, terminal

        tab = str(entry.get("iterm_session_id") or "")
        if not tab:
            return "no tab recorded", True
        if self._incarnation_runs(entry):
            return f"{OWNER_AMBIGUOUS}: the session's process {entry['pid']} still runs", False
        if bridge_target.parse_tty_tab(tab) is not None:
            return self._tty_owner_problem(entry, tab)
        info = self.bridge.tab_vars(tab)
        if info is None:
            return f"{OWNER_AMBIGUOUS}: the pane could not be read", False
        have = snapshot.normalize_tty(info.get("tty"))
        if entry.get("tty") and have and have != entry["tty"]:
            why = f"the pane is on {have}, the session ran on {entry['tty']}"
            return f"pane_owner_changed: {why}", True
        job = str(info.get("jobPid") or "")
        table = self.bridge.ps_table()
        if not have or not job.isdigit() or snapshot.ps_timed_out(table):
            return f"{OWNER_AMBIGUOUS}: no tty, foreground process or ps table read", False
        pid, sid = int(entry.get("pid") or 0), str(entry["session_id"])
        others = [
            s
            for s in self.bridge.discover()
            if s.alive and s.pid > 0 and not (s.session_id == sid and s.pid == pid)
        ]
        for proc in _ancestry(int(job), table):
            if proc == pid:
                continue  # the exited incarnation's number (gone: checked above)
            rows = [s for s in others if s.pid == proc]
            if rows:
                why = f"session {rows[0].session_id} (pid {proc}) runs in the pane"
                return f"pane_owner_changed: {why}", True
            if _claude_program(table.get(proc)):
                return f"pane_owner_changed: another claude (pid {proc}) runs in the pane", True
        on_tty = sorted(s.session_id for s in others if terminal.pid_tty(s.pid, table) == have)
        if on_tty:
            why = f"session {', '.join(on_tty)} still runs on the pane's tty {have}"
            return f"{OWNER_AMBIGUOUS}: {why}", True
        return "", False

    def _tty_owner_problem(self, entry: dict[str, Any], tab: str) -> tuple[str, bool]:
        """:meth:`_pane_owner_problem` of a tty tab (tp#3467 B9a), the exited incarnation
        already proven gone: the tab is the recorded tty, no other registered session and no
        ``claude`` runs on it, and some process (the tab's shell) still holds it — a tty no
        process holds is a closed tab, never closed again (another tab may take the tty)."""
        from . import bridge_target, snapshot, terminal

        ref = bridge_target.parse_tty_tab(tab)
        tty = ref[1] if ref is not None else ""
        if entry.get("tty") and tty != entry["tty"]:
            return f"pane_owner_changed: the tab is {tty}, the session ran on {entry['tty']}", True
        table = self.bridge.ps_table()
        if not table or snapshot.ps_timed_out(table):
            return f"{OWNER_AMBIGUOUS}: no ps table read", False
        pid, sid = int(entry.get("pid") or 0), str(entry["session_id"])
        others = sorted(
            s.session_id
            for s in self.bridge.discover()
            if s.alive
            and s.pid > 0
            and not (s.session_id == sid and s.pid == pid)
            and terminal.pid_tty(s.pid, table) == tty
        )
        if others:
            return f"pane_owner_changed: session {', '.join(others)} runs on {tty}", True
        holders = [p for p in table if p != pid and terminal.pid_tty(p, table) == tty]
        if any(_claude_program(table[p]) for p in holders):
            return f"pane_owner_changed: another claude runs on {tty}", True
        if not holders:
            return f"tab_gone: no process holds {tty} any more", True
        return "", False

    def _close_pane(self, entry: dict[str, Any]) -> None:
        problem, kept = self._pane_owner_problem(entry)
        if problem:
            if kept:
                entry["pane_kept"] = problem
            self._untouched(entry, "close", problem)
            self.note(entry, problem)
            return
        closed = self.deps.close_pane(str(entry["iterm_session_id"]))
        if closed:
            entry.pop("coverage", None)
            self.set_state(entry, ST_PANE_CLOSED, "", closed=closed)
        else:
            self.note(entry, "pane_close_failed")

    # -- the deadline ------------------------------------------------------- #
    def _salvage(self, entry: dict[str, Any]) -> None:
        """A bounded facts-only payload as a deferred transfer, flagged ``degraded``."""
        sid = str(entry["session_id"])
        if not entry.get("account"):
            entry["salvage_error"] = entry.get("account_problem") or "no account label"
            self.save()
            return
        if entry.get("transfer_id") and not entry.get("transfer_revoked"):
            entry["salvage_error"] = "the clean transfer could not be revoked"
            self.save()
            return
        if not entry.get("salvage_key"):
            entry["salvage_key"] = f"{self.gen}:{sid}{SALVAGE_SUFFIX}"
            self.save()  # durable BEFORE the call: a retry repeats the same key
        argv = ["start", "-s", sid, "-A", str(entry["account"]), "-L", "-F"]
        if entry.get("transfer_id"):  # its clean handoff was prepared (validated), then revoked
            argv.append("-H")
        argv += ["-K", str(entry["salvage_key"]), "-j"]
        code, out, err = self.deps.ccc(argv)
        doc = _json_doc(out)
        if code == 0 and doc.get("transfer") and doc.get("state") == "deferred":
            entry.pop("salvage_error", None)
            self.set_state(
                entry,
                ST_SALVAGE_DEFERRED,
                str(entry.get("hard_reason") or entry.get("reason") or ""),
                degraded=True,
                salvage_transfer=str(doc["transfer"]),
                salvage_target=str(doc.get("target_session") or ""),
                salvage_digest=str(doc.get("prompt_sha256") or ""),
            )
            return
        entry["salvage_error"] = _tail(err) or str(doc.get("failure") or f"exit {code}")
        self.save()

    def _keep_unconfirmed(self, entry: dict[str, Any]) -> None:
        """tp#3247 B10b: an acknowledged entry (validated handoff, deferred transfer) without
        exit proof keeps its clean transfer — ``exit_unconfirmed`` with the ack's transcript
        stamp — while the transcript still equals that stamp."""
        ack = entry.get("ack")
        if (
            entry["state"] not in (ST_TRANSFER_DEFERRED, ST_CLOSE_INTENT)
            or not isinstance(ack, dict)
            or not entry.get("transfer_id")
            or entry.get("transfer_revoked")
            or ack.get("payload_digest") != entry.get("payload_digest")
        ):
            return
        stamp = self._transcript_stamp(entry)
        if stamp is None or stamp != ack.get("transcript_stamp"):
            entry["exit_unconfirmed_refused"] = "transcript changed after the acknowledgment"
            return
        entry[EXIT_UNCONFIRMED] = {
            "transcript_stamp": ack["transcript_stamp"],
            "terminal_proof": ack.get("terminal_proof") is not False,
            "at": self._stamp(),
        }

    def _salvage_at_resume(self, entry: dict[str, Any]) -> None:
        """tp#3247 B10b (overseer option A): the clean transfer stays deferred (one live
        transfer per source), so no salvage transfer is stored now: its key is recorded and
        ``ccc reboot-resume`` prepares it only when it does not launch the clean handoff."""
        sid = str(entry["session_id"])
        if not entry.get("salvage_key"):
            entry["salvage_key"] = f"{self.gen}:{sid}{SALVAGE_SUFFIX}"
        self.set_state(
            entry,
            ST_SALVAGE_PENDING_RESUME,
            str(entry.get("hard_reason") or entry.get("reason") or ""),
            degraded=True,
        )

    def finish(self) -> None:
        """Every entry without a clean-exit receipt is ``hard`` and gets its salvage; an
        acknowledged one without exit proof keeps its clean transfer and leaves the salvage
        to ``ccc reboot-resume`` (B10b)."""
        self._until = self.deps.monotonic() + FINISH_BUDGET_SEC
        for entry in self.data["entries"]:
            if entry["state"] in RUNNING_STATES:
                last = entry.get("reason") or entry["state"]
                self._keep_unconfirmed(entry)
                self.hard(entry, f"deadline ({entry['state']}: {last})")
        for entry in self.data["entries"]:
            if entry["state"] != ST_HARD:
                continue
            if entry.get(EXIT_UNCONFIRMED):
                self._salvage_at_resume(entry)
                continue
            self._revoke(entry, str(entry.get("hard_reason") or "hard"))
            self._salvage(entry)
        for entry in self.data["entries"]:
            if entry["state"] == ST_SALVAGE_DEFERRED:
                self._protect_salvage(entry)

    # -- the run ----------------------------------------------------------- #
    def pending(self) -> list[dict[str, Any]]:
        return [
            e
            for e in self.data["entries"]
            if e["state"] not in FINAL_STATES and not e.get("pane_kept")
        ]

    def _running(self) -> bool:
        return any(e["state"] in RUNNING_STATES for e in self.data["entries"])

    def close_book(self) -> None:
        """Finish an interrupted park without another round over the sessions: an exit that
        already happened is recorded, everything else is a leftover (:meth:`finish`). Nothing
        is asked, signalled or closed."""
        self._until = self.deps.monotonic() + FINISH_BUDGET_SEC
        for entry in self.data["entries"]:
            if entry["state"] == ST_CLOSE_INTENT:
                if not self.deps.pid_alive(int(entry["ack"]["pid"])):
                    self._terminate(entry)  # gone: its receipt or ``hard``, no signal
            elif entry["state"] == ST_TRANSFER_DEFERRED and self._unproven(entry):
                self._exited_unsignalled(entry)
        self.finish()
        self.data["phase"] = "parked"
        self.save()

    def _poll(self) -> None:
        if self.on_pass is not None:
            self.on_pass(self.path, self.data)

    def run(self, deadline_mono: float) -> None:
        self._until = deadline_mono
        while True:
            self.rescan()
            for entry in self.pending():
                self.step(entry)
            self._poll()
            if not self._running():
                if self.rescan():  # a late arrival: another pass for it
                    continue
                break
            if self.deps.monotonic() >= deadline_mono:
                break
            self.deps.sleep(PASS_SEC)
        self.finish()
        for entry in self.pending():
            if entry["state"] == ST_EXITED:
                self._close_pane(entry)
        self._poll()
        self.data["phase"] = "parked"
        self.save()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def summary(data: dict[str, Any], path: Path | None) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for entry in data.get("entries", []):
        counts[entry["state"]] = counts.get(entry["state"], 0) + 1
    keys = (
        "session_id",
        "state",
        "reason",
        "activity",
        "pane",
        "pid",
        "tty",
        "cwd",
        "transfer_id",
        "coverage",
        CLOSE_BY_HAND_KEY,
        EXIT_UNCONFIRMED,
        NEVER_PROMPTED,
        CONVERSATION_MISSING,
    )
    return {
        "generation": data.get("generation"),
        "manifest": str(path) if path else None,
        "phase": data.get("phase"),
        REOPEN_IDLE: bool(data.get(REOPEN_IDLE)),
        "boot_id": data.get("boot_id"),
        "snapshot": data.get("snapshot"),
        "snapshot_error": data.get("snapshot_error"),
        ITERM_UNRESPONSIVE: data.get(ITERM_UNRESPONSIVE),
        "counts": counts,
        "degraded": sum(1 for e in data.get("entries", []) if e.get("degraded")),
        "reservation_missing": [
            e.get("session_id") for e in data.get("entries", []) if e.get("reservation_missing")
        ],
        # tp#3467 B9a: sessions never parked (no draft read): the user closes them by hand
        CLOSE_BY_HAND_KEY: [
            e.get("session_id")
            for e in data.get("entries", [])
            if e.get("state") == ST_REFUSED and e.get(CLOSE_BY_HAND_KEY)
        ],
        "entries": [
            {
                **{k: e.get(k) for k in keys},
                "salvage_transfer": e.get("salvage_transfer"),
                "reservation": (e.get("reservation") or {}).get("state"),
                "salvage_reservation": (e.get("salvage_reservation") or {}).get("state"),
            }
            for e in data.get("entries", [])
        ],
    }


def _print(result: dict[str, Any], as_json: bool, out: Any) -> None:
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False), file=out)
        return
    head = "dry run — " if result.get("dry_run") else ""
    print(
        f"{head}reboot-park {result['generation']}: {result['counts'] or 'no sessions'}", file=out
    )
    if result.get("manifest"):
        print(f"manifest: {result['manifest']}", file=out)
    for e in result["entries"]:
        why = f" ({e['reason']})" if e.get("reason") else ""
        print(f"  {e['session_id']}  {e['state']}{why}", file=out)


def _mark_open(root: Path, data: dict[str, Any]) -> None:
    write_manifest(
        active_path(root),
        {"generation": data["generation"], "deadline_at": data["deadline_at"]},
    )


def _dry_run(  # pylint: disable=too-many-arguments
    deps: ParkDeps,
    bridge: BridgeDeps,
    path: Path,
    gen: str,
    only: Sequence[str],
    *,
    skip: bool,
    reopen: bool = False,
) -> dict[str, Any]:
    """``-n``: the recorded entries of an existing manifest, else the inventory (with the
    idle skip a real run would record); changes nothing."""
    data: dict[str, Any] = {
        "generation": gen,
        "phase": "dry_run",
        "boot_id": deps.boot_id(),
        "snapshot": None,
        REOPEN_IDLE: reopen,
    }
    if path.exists():
        data["entries"] = load_manifest(path)["entries"]
    else:
        data["entries"] = inventory(deps, bridge, only)
        if skip:
            at = deps.now().isoformat(timespec="seconds")
            skip_idle(deps, data["entries"], at, reopen=reopen)
    result = summary(data, None)
    result["dry_run"] = True
    return result


# pylint: disable-next=too-many-arguments,too-many-locals,too-many-branches,too-many-statements
def park(
    deps: ParkDeps,
    *,
    generation: str | None = None,
    deadline_min: float = DEFAULT_DEADLINE_MIN,
    only: Sequence[str] = (),
    hold_token: str | None = None,
    dry_run: bool = False,
    fields: dict[str, Any] | None = None,
    on_open: Callable[[Path, dict[str, Any]], None] | None = None,
    idle: bool = True,
    on_pass: Callable[[Path, dict[str, Any]], None] | None = None,
    reopen_idle: bool = False,
    finish_only: bool = False,
) -> dict[str, Any]:
    """Run (or continue) one park generation; the summary (raises ``RuntimeError``).

    *idle* ``False`` (``ccc update-window``, ``ccc reboot-park`` without ``-a``/``-o``)
    records every session that is not running at the inventory ``idle_skipped``
    (:func:`skip_idle`); ``True`` parks every session; a scoped park (*only*) always parks
    the named ones. Recorded in a NEW manifest as ``skip_idle``.

    *reopen_idle* records every idle session, a scoped park's too, for reopening after a
    proven restart (module doc). Recorded in a NEW manifest; a continued run keeps its own.

    *finish_only* closes the book of an existing, interrupted generation
    (:meth:`Parker.close_book`) instead of continuing it.

    *fields* are recorded in a NEW manifest only (``ccc update-window``'s window, window
    end and hold end: a continued run never changes them); core keys win. *on_open* runs
    once the manifest is durable and marked open, before the first pass (the tick's
    headless checkpoints); it saves what it adds to the manifest itself. *on_pass* runs after
    every pass and once after the finish (tp#3247 B9b: the headless ledger poll), the same.
    """
    if generation is not None and not _GEN_RE.match(generation):
        raise RuntimeError(f"invalid generation id {generation!r}")
    if deadline_min <= 0:
        raise RuntimeError("the deadline must be positive")
    bridge = deps.bridge()
    root = deps.root()
    started = deps.monotonic()
    now = deps.now()
    gen = generation or new_generation(now)
    path = manifest_path(root, gen)
    skip = reopen_idle or (not idle and not only)
    if dry_run:
        return _dry_run(deps, bridge, path, gen, only, skip=skip, reopen=reopen_idle)
    with park_lock(root):
        boot = deps.boot_id()
        if not boot:
            raise RuntimeError("cannot read the boot id — nothing parked")
        if path.exists():
            data = load_manifest(path)
            if data.get("boot_id") != boot:
                raise RuntimeError(
                    f"manifest {gen} belongs to another boot — `ccc reboot-resume` owns it"
                )
            if data.get("version") != VERSION:
                raise RuntimeError(
                    f"manifest {gen} is a version-{data.get('version')} manifest — "
                    "`ccc reboot-resume` owns it"
                )
            if resume_begun(data):
                raise RuntimeError(f"the resume of {gen} has begun — no park touches it again")
            if finish_only:
                active_path(root).unlink(missing_ok=True)  # the Stop hook asks no one any more
                Parker(deps, bridge, path, data).close_book()
                return summary(data, path)
            deadline_mono = started + max(
                0.0,
                (datetime.fromisoformat(str(data["deadline_at"])) - now).total_seconds(),
            )
        elif finish_only:
            raise RuntimeError(f"no manifest {gen} to finish")
        else:
            try:
                snap = deps.snapshot()
                snap_error = ""
            except (RuntimeError, OSError) as exc:
                snap, snap_error = "", str(exc)
            data = {
                **(fields or {}),
                "version": VERSION,
                "generation": gen,
                "boot_id": boot,
                "created_at": now.isoformat(timespec="seconds"),
                "deadline_min": deadline_min,
                "deadline_at": (now + timedelta(minutes=deadline_min)).isoformat(
                    timespec="seconds"
                ),
                "hold_token": hold_token,
                "snapshot": snap or None,
                "snapshot_error": snap_error or None,
                "handoff_dir": str(root / gen),
                "only": list(only),
                "skip_idle": skip,
                REOPEN_IDLE: reopen_idle,
                "phase": "parking",
                "entries": inventory(deps, bridge, only),
            }
            if data["skip_idle"]:
                skip_idle(deps, data["entries"], data["created_at"], reopen=reopen_idle)
            write_manifest(path, data)  # every park request is durable BEFORE any send
            deadline_mono = started + deadline_min * 60
        _ensure_dir(root / gen)
        _mark_open(root, data)
        try:
            if on_open is not None:
                on_open(path, data)
            parker = Parker(deps, bridge, path, data)
            parker.on_pass = on_pass
            parker.run(deadline_mono)
        finally:
            active_path(root).unlink(missing_ok=True)
    return summary(data, path)


def run(args: argparse.Namespace, deps: ParkDeps | None = None) -> int:
    """``ccc reboot-park`` entry point."""
    try:
        result = park(
            deps or ParkDeps(),
            generation=args.generation,
            deadline_min=args.deadline,
            only=args.only or (),
            hold_token=args.hold_token,
            dry_run=args.dry_run,
            idle=bool(getattr(args, "all", False)),
        )
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print(result, args.json, sys.stdout)
    return 0
