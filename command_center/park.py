#!/usr/bin/env python3
"""Parked prompts: register a ready-made prompt now, auto-fire it at token reset.

The composer draft of a Claude Code session lives only in process memory, so a
prompt "typed but not sent" can never be captured after the fact. ``ccc park``
replaces that habit: the prompt is registered FIRST as a persistent future-job
draft row (armed with ``fire_at``/``fire_window``), then this process waits in
the same terminal tab — live countdown in the tab title — and launches the job
through the one canonical path (``cmd_start_job``: account pin, guards, atomic
claim) when the selected rate-limit window resets. If the tab dies, the armed
row survives and the daemon's :func:`~command_center.daemon` fallback fires it
in a new tab instead.

Scheduling is deterministic: the fire time is the selected window's
``resets_at`` plus a small buffer, regardless of utilization — "how used is the
window" is shown to the user but never decides the schedule. Missing or
unusable usage data is a loud registration error, never treated as "available
now". At fire time the job's OWN window (and only that window — an exhausted
weekly window must not hold back a five-hour job) can postpone the launch when a
FRESH authoritative snapshot still shows it 100% used; that predicate is
convergent because utilization falls below 100 at the window boundary, unlike
``resets_at`` which always lies ahead once any new usage lands.
"""

# Lazy in-function imports keep `ccc` CLI startup fast and break the cli<->park
# import cycle (cmd_park lives in cli, the fire path calls back into cmd_start_job).
# pylint: disable=import-outside-toplevel

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import argparse
import os
import select
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Any

from . import accounts, config, terminal, usage

# The fire-time formatting lives in the stdlib-only `slrender` (the lean `ccc statusline`
# path, tp#1806); re-exported so `park.format_fire` & co. keep working.
from .slrender import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    FIRE_GRACE_SEC,
    _span,
    format_fire,
)
from .store import Store

if TYPE_CHECKING:  # the seam's type only — importing peek eagerly would cost every `ccc`
    from .bridge_target import BridgeDeps
    from .models import Session
    from .peek import Frontmost

WINDOW_CHOICES = ("five_hour", "seven_day")
# Windows ccc no longer tracks, mapped to the one an armed job stored under them now
# fires on. A job armed before the Fable weekly window was dropped still carries
# ``fable_week`` in its row; it is read as the plain weekly window.
_RETIRED_WINDOWS = {"fable_week": "seven_day"}
DEFAULT_BUFFER_SEC = 90
# Conservative argv budget: macOS ARG_MAX is ~1 MB including the environment; the
# prompt travels as ONE argv element of `claude`, so cap well below the ceiling.
MAX_PROMPT_BYTES = 200_000
# Re-arm-forward lease: the daemon pushes fire_at this far ahead BEFORE dispatching,
# so a crash mid-dispatch (or a tab that opened but never ran) retries — never lost.
FIRE_RETRY_SEC = 900
# postpone_until only trusts an OAuth fetch at most this old (fresh exhaustion).
POSTPONE_FRESH_SEC = 600
_POSTPONE_SLACK_SEC = 60
_TICK_SEC = 5.0


# ---- pure helpers (unit-tested) --------------------------------------------


def normalize_window(name: str) -> str:
    """*name* with a retired window mapped to its replacement (see :data:`_RETIRED_WINDOWS`).

    The one place a STORED window name is read back: a value outside
    :data:`WINDOW_CHOICES` that is not retired is returned unchanged (and then matches no
    window, so it can neither fire nor postpone a job).
    """
    return _RETIRED_WINDOWS.get(name, name)


def _window(snapshot: usage.Usage | None, name: str) -> usage.Window | None:
    name = normalize_window(name)
    if snapshot is None or name not in WINDOW_CHOICES:
        return None
    win = getattr(snapshot, name, None)
    return win if isinstance(win, usage.Window) else None


def fire_time(
    snapshot: usage.Usage | None,
    window: str,
    now: int,
    buffer_sec: int = DEFAULT_BUFFER_SEC,
) -> int | None:
    """Epoch second a prompt parked on *window* fires, or ``None`` without a usable reset.

    Deterministic: the window's ``resets_at`` + *buffer_sec*, regardless of
    utilization. ``None`` when the snapshot is missing, the window is absent, or its
    ``resets_at`` is not in the future — the caller must treat that as UNKNOWN (a
    registration error after one fetch attempt), never as "available now".
    """
    win = _window(snapshot, window)
    if win is None or win.resets_at <= now:
        return None
    return int(win.resets_at) + max(0, int(buffer_sec))


def postpone_until(
    snapshot: usage.Usage | None,
    fire_window: str,
    now: int,
    *,
    buffer_sec: int = DEFAULT_BUFFER_SEC,
    min_fresh_sec: int = POSTPONE_FRESH_SEC,
) -> int | None:
    """New fire time when the job's OWN window is freshly observed still exhausted.

    Only the job's selected window counts (an exhausted ``seven_day`` never holds a
    ``five_hour`` job), and only a fresh authoritative snapshot
    (``oauth_fetched_at`` within *min_fresh_sec*) showing >= 100% utilization with a
    future reset postpones. Stale or missing data returns ``None``: fire at the
    recorded time rather than holding a job on unknown data.
    """
    if snapshot is None or not fire_window:
        return None
    if now - snapshot.oauth_fetched_at > min_fresh_sec:
        return None
    win = _window(snapshot, fire_window)
    if win is None:
        return None
    if win.used_percentage >= 100.0 and win.resets_at > now + _POSTPONE_SLACK_SEC:
        return int(win.resets_at) + max(0, int(buffer_sec))
    return None


def prompt_size_error(prompt: str) -> str | None:
    """Reject prompts that could not survive the single-argv launch (E2BIG)."""
    size = len(prompt.encode("utf-8", errors="replace"))
    if size > MAX_PROMPT_BYTES:
        return (
            f"error: prompt is {size} bytes — larger than the {MAX_PROMPT_BYTES} byte "
            'argv budget for `claude "<prompt>"`; split it or reference a file instead'
        )
    return None


# ---- prompt acquisition -----------------------------------------------------


def _clipboard_text() -> tuple[str | None, str | None]:
    """The clipboard content via pbpaste — ``(text, error)``, exactly one set."""
    try:
        out = subprocess.run(["pbpaste"], capture_output=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"error: could not read the clipboard (pbpaste): {exc}"
    text = out.stdout.decode("utf-8", errors="replace").strip()
    return (text, None) if text else (None, "error: clipboard is empty")


def _pick_editor() -> tuple[list[str] | None, str | None]:
    """A runnable editor argv: ``$EDITOR`` → ``$VISUAL`` → vim → vi → nano.

    Returns ``(argv, note)``: *note* is a stderr warning when the configured
    editor's binary is missing (the ``EDITOR='code -w'`` with no ``code`` on PATH
    failure), or the final error message when nothing at all is runnable.
    """
    import shutil

    configured = (os.environ.get("EDITOR") or os.environ.get("VISUAL") or "").strip()
    candidates = ([configured] if configured else []) + ["vim", "vi", "nano"]
    tried: list[str] = []
    for index, candidate in enumerate(candidates):
        argv = shlex.split(candidate)
        if argv and shutil.which(argv[0]):
            note = None
            if configured and index > 0:
                note = f"warning: configured editor {configured!r} not found — using {argv[0]}"
            return argv, note
        tried.append(argv[0] if argv else candidate)
    return None, f"error: no usable editor (tried: {', '.join(tried)})"


def _editor_prompt(initial: str = "") -> tuple[str | None, str | None]:
    """Capture the prompt via a text editor on a temp file — ``(text, error)``."""
    argv, note = _pick_editor()
    if argv is None:
        return None, note
    if note:
        print(note, file=sys.stderr)
    fd, path = tempfile.mkstemp(prefix="ccc-park-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(initial)
        code = subprocess.call([*argv, path])
        if code != 0:
            return None, f"error: editor exited {code} — nothing parked"
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read().strip()
    except OSError as exc:
        return None, f"error: could not run the editor ({' '.join(argv)}): {exc}"
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return (text, None) if text else (None, "error: empty prompt — nothing parked")


def _capture_interactive(
    header: str, initial: str, *, force_editor: bool
) -> tuple[str | None, str | None]:
    """Interactive prompt capture: the floating park panel, editor as the fallback.

    The panel (:mod:`command_center.parkpanel`) is the default surface — the same
    habit as the s+p peek panel, but editable. ``-e/--editor`` (or a non-macOS /
    AppKit-less environment) routes to the editor chain instead. Returns
    ``(text, error)``; a cancelled panel is ``(None, None)`` — the caller reports
    "nothing parked" without an error.
    """
    if not force_editor and sys.platform == "darwin":
        try:
            from . import parkpanel

            return parkpanel.capture_prompt(header, initial), None
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # AppKit failures are wild; degrade, never die
            print(f"note: park panel unavailable ({exc}) — using the editor", file=sys.stderr)
    return _editor_prompt(initial)


def _resolve_prompt(args: argparse.Namespace, header: str) -> tuple[str | None, str | None]:
    """The prompt from (in precedence order) argv, piped stdin, panel/editor.

    ``-c/--clipboard`` prefills the interactive surface for review/editing; it is
    used verbatim only when stdin is not a TTY (no UI can be shown there). Returns
    ``(prompt, error)``; ``(None, None)`` means the user cancelled.
    """
    if getattr(args, "prompt", None):
        return str(args.prompt), None
    initial = ""
    if getattr(args, "clipboard", False):
        clip, err = _clipboard_text()
        if err:
            return None, err
        initial = clip or ""
    if not sys.stdin.isatty():
        if initial:
            return initial, None  # no TTY to review on — the clipboard is used verbatim
        text = sys.stdin.read().strip()
        return (text, None) if text else (None, "error: empty prompt on stdin")
    return _capture_interactive(header, initial, force_editor=getattr(args, "editor", False))


# ---- the waiter --------------------------------------------------------------


def _control_tty() -> IO[bytes] | None:
    """The controlling terminal for Enter-detection — NOT stdin.

    A piped prompt leaves stdin at EOF (permanently ``select``-readable), which
    would turn "Enter fires early" into an instant unintended launch. Without a
    controlling TTY early-fire is disabled and the waiter is a pure timer.
    """
    try:
        return open("/dev/tty", "rb", buffering=0)  # noqa: SIM115 - caller closes
    except OSError:
        return None


def _await_enter(tty: IO[bytes] | None, timeout: float) -> bool:
    """True when a line arrives on *tty* within *timeout* (False = tick elapsed)."""
    if tty is None:
        time.sleep(max(0.0, timeout))
        return False
    ready, _, _ = select.select([tty], [], [], max(0.0, timeout))
    if not ready:
        return False
    return bool(tty.readline())


def _status_line(text: str) -> None:
    sys.stdout.write(f"\r\033[K{text}")
    sys.stdout.flush()


def _wait_until_fire(  # pylint: disable=too-many-locals  # one countdown loop, flat on purpose
    session_id: str, fire_at: int, fire_window: str, label: str, *, no_auto: bool
) -> str:
    """Count down in this tab until the job should launch.

    Returns ``"fire"`` or ``"cancel"``. Absolute wall-clock deadline (Mac sleep/wake
    safe); the tab title carries the countdown; Enter (on the controlling TTY) fires
    early; Ctrl-C cancels. At the deadline one fresh usage fetch may postpone when
    the job's own window is still exhausted (see :func:`postpone_until`) — the DB row
    is kept in step so the daemon fallback agrees with what the user sees.
    """
    tty = _control_tty()
    last_title = ""
    checked_postpone = False
    try:
        while True:
            now = int(time.time())
            remaining = fire_at - now
            if remaining <= 0:
                if not checked_postpone:
                    checked_postpone = True
                    usage.fetch_claude_usage(label)  # best-effort refresh (throttling inside)
                    postponed = postpone_until(usage.read_usage(label), fire_window, now)
                    if postponed is not None and postponed > fire_at:
                        fire_at = postponed
                        checked_postpone = False
                        with Store() as store:
                            store.update_fields(session_id, fire_at=fire_at)
                        print(
                            f"\n{fire_window} window still exhausted — "
                            f"postponed: {format_fire(fire_at, now)}"
                        )
                        continue
                if no_auto:
                    # Manual mode: disarm in the DB first, or the daemon would fire
                    # this job in a NEW tab while we sit here waiting for Enter.
                    with Store() as store:
                        store.update_fields(session_id, fire_at=0)
                    terminal.set_tab("🟢 ready", None)
                    sys.stdout.write("\a")
                    _status_line("🟢 tokens reset — press Enter to launch (Ctrl-C keeps the job)")
                    if tty is None:
                        input()
                    else:
                        tty.readline()
                return "fire"
            hours, rest = divmod(remaining, 3600)
            minutes, seconds = divmod(rest, 60)
            clock = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"
            hhmm = time.strftime("%H:%M", time.localtime(fire_at))
            enter_hint = " — Enter = now · Ctrl-C = cancel" if tty is not None else ""
            _status_line(f"⏳ fires {hhmm} (in {clock}){enter_hint}")
            title = f"⏳{_span(remaining)} → auto"
            if title != last_title:
                terminal.set_tab(title, None)
                last_title = title
            if _await_enter(tty, min(_TICK_SEC, remaining)):
                return "fire"
    except KeyboardInterrupt:
        return "cancel"
    finally:
        if tty is not None:
            tty.close()
        sys.stdout.write("\n")
        sys.stdout.flush()


# ---- the command --------------------------------------------------------------


def _compute_fire(
    label: str, window: str, now: int, buffer_sec: int
) -> tuple[int | None, usage.Usage | None]:
    """``(fire_at, snapshot)`` for *label*'s *window* — ``(None, …)`` when unusable.

    Window boundaries don't move, so a cached ``resets_at`` still in the future is
    usable as-is; one OAuth fetch is attempted only when the cache yields nothing.
    """
    snapshot = usage.read_usage(label)
    fire_at = fire_time(snapshot, window, now, buffer_sec)
    if fire_at is None:
        snapshot = usage.fetch_claude_usage(label) or snapshot
        fire_at = fire_time(snapshot, window, now, buffer_sec)
    return fire_at, snapshot


def _derive_aim(aim: str, prompt: str) -> str:
    """The job's AIM: an explicit *aim* wins, else the prompt's first non-empty line."""
    aim = (aim or "").strip()
    if aim:
        return aim
    first = next((line.strip() for line in prompt.splitlines() if line.strip()), "parked prompt")
    return first[:80]


def run_park(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements,too-many-branches,too-many-statements,too-many-locals
    """``ccc park`` — register a parked prompt, wait in this tab, launch at reset."""
    from . import automated

    # tp#1698: parking arms a fire (a deferred session start), which an AI_AUTOMATED
    # caller never does — refuse before any capture or state change (observe only logs).
    if automated.refuse_start("", "park", key="-", cwd=os.getcwd()):
        print(
            "skipped: automated session start; nothing parked",
            file=sys.stderr,
        )
        return automated.EXIT_SKIPPED
    if getattr(args, "grab", False):
        return _run_grab(args)
    if sys.platform == "darwin" and not getattr(args, "editor", False):
        from . import parkpanel

        parkpanel.warm_appkit()  # overlap the framework load with the work below
    from .colors import short_folder
    from .models import short_id

    now = int(time.time())
    window = getattr(args, "window", "five_hour")
    buffer_sec = int(getattr(args, "buffer", DEFAULT_BUFFER_SEC))
    config_dir = accounts.env_config_dir()
    label = accounts.effective_account_label(config_dir)
    cwd = os.getcwd()

    # Fire time FIRST (cheap): the capture surface shows it, and an unusable reset
    # must refuse before any typing effort is invested.
    fire_at = 0
    snapshot: usage.Usage | None = None
    if not getattr(args, "now", False):
        fire_at_opt, snapshot = _compute_fire(label, window, now, buffer_sec)
        if fire_at_opt is None:
            print(
                f"error: no usable {window} reset time for account '{label}' — run one "
                "Claude turn (the statusline captures usage) or check `ccc doctor`, "
                "or park with -N/--now to launch immediately",
                file=sys.stderr,
            )
            return 1
        fire_at = fire_at_opt

    header = f"{short_folder(cwd)}  ·  {label}  ·  " + (
        format_fire(fire_at, now) if fire_at else "launches immediately"
    )
    prompt, err = _resolve_prompt(args, header)
    if err:
        print(err, file=sys.stderr)
        return 1
    if prompt is None:
        print("cancelled — nothing parked")
        return 130
    size_err = prompt_size_error(prompt)
    if size_err:
        print(size_err, file=sys.stderr)
        return 1

    if fire_at:
        win = _window(snapshot, window)
        used = f"{win.used_percentage:.0f}%" if win is not None else "?"
        print(f"{window} window at {used} for '{label}' — {format_fire(fire_at, now)}")
        # Courtesy only (utilization never decides the schedule): a barely-used
        # window usually means the park was reflex, not need — offer to start now.
        if win is not None and win.used_percentage < 50 and sys.stdin.isatty():
            try:
                answer = input("window is <50% used — schedule anyway? [Y = wait / n = start now] ")
            except (EOFError, KeyboardInterrupt):
                print("\nnothing parked")
                return 130
            if answer.strip().lower() in ("n", "no", "now"):
                fire_at = 0

    import uuid

    session_id = str(uuid.uuid4())
    aim = _derive_aim(getattr(args, "aim", None) or "", prompt)
    with Store() as store:
        parked = store.create_draft(
            session_id,
            cwd,
            aim,
            prompt=prompt,
            config_dir=config_dir,
            fire_at=fire_at,
            fire_window=(window if fire_at else ""),
        )
    # tp#1512: parking is a human registration — the deliberate (narrowed, logged) trust
    # grant, so the --auto launch at reset only has to check it.
    accounts.grant_registration_trust(parked.config_dir, parked.cwd)
    cfg = config.load_config()
    if cfg.future_files:
        from .spawn import spawn_ccc

        spawn_ccc(["sync-future"])  # mirror the row; deliberately NO score-aim spawn
    print(f"parked as future job {short_id(session_id)} — the prompt is safe in the store")

    if fire_at:
        outcome = _wait_until_fire(
            session_id, fire_at, window, label, no_auto=getattr(args, "no_auto", False)
        )
        if outcome == "cancel":
            with Store() as store:
                store.update_fields(session_id, fire_at=0)
            terminal.set_tab(short_folder(cwd), None)
            print(
                f"cancelled — kept as future job {short_id(session_id)} (auto-fire off); "
                f"start it with:  ccc start-job {session_id}"
            )
            return 130

    terminal.set_tab(aim[:24], None)
    # Same tab, same process family: launch through the ONE canonical path (account
    # pin, guards, atomic claim, resume-awareness). cmd_start_job execs claude and
    # never returns on success. Imported here to avoid a module-level cycle with cli.
    from . import cli  # pylint: disable=cyclic-import  # the one canonical start-job path

    rc = cli.cmd_start_job(argparse.Namespace(session_id=session_id, force=False, auto=True))
    print(
        f"launch failed (exit {rc}) — the job survives; retry with: ccc start-job {session_id}",
        file=sys.stderr,
    )
    return rc


@dataclass(frozen=True)
class GrabOptions:
    """The per-invocation inputs of ONE ``ccc park -g`` (q+p) grab — everything but the seams.

    The Karabiner chord always passes bare ``-g``, i.e. these defaults; a flag only ever
    reaches :func:`grab` from the cold CLI. That is the tp#70 D2/V13 contract: the
    resident panel server is invisible to per-invocation controls, because it only ever
    serves the flag-less chord and therefore only ever builds ``GrabOptions()``.
    """

    window: str = "five_hour"
    buffer_sec: int = DEFAULT_BUFFER_SEC
    now: bool = False  # -N: skip the wait (deliver / launch immediately)
    new_job: bool = False  # -j: force a detached job even over a live session
    clipboard: bool = False  # -c: prefill the panel from the clipboard
    aim: str = ""  # -a: explicit AIM (else derived from the prompt's first line)

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> GrabOptions:
        """The options one ``ccc park -g`` argv asks for."""
        return cls(
            window=getattr(args, "window", "five_hour"),
            buffer_sec=int(getattr(args, "buffer", DEFAULT_BUFFER_SEC)),
            now=bool(getattr(args, "now", False)),
            new_job=bool(getattr(args, "new_job", False)),
            clipboard=bool(getattr(args, "clipboard", False)),
            aim=(getattr(args, "aim", None) or "").strip(),
        )


# How long the panel's caller waits for the (worker-thread) target resolution after the
# prompt is typed. Past it the prompt is saved UNARMED rather than lost — see `grab`.
RESOLVE_JOIN_SEC = 15.0


def _attach_blocker(  # pylint: disable=too-many-return-statements  # one exit per failed proof
    session: Session, live: Any, deps: BridgeDeps | None
) -> str:
    """Why the panel may NOT attach to *session* (``""`` = it may), tp#3397 B5.

    Attach needs a delivery the bridge can make (:func:`bridge_target.guarded_paste`): a
    live interactive session (*live*, the panel's one registry read) in iTerm (its
    stored tab) or in Ghostty, where the recorded terminal identity must still hold for
    the registry's pid, the drive helper (the external launcher, config
    ``term_open_cmd``) must resolve and — while the input-box guard is on — the draft
    check (``bridge_draft_read``) must be available. The reason is shown in the panel
    header; the prompt then becomes a separate job.
    """
    from . import bridge_target, termfocus

    if live is None or not live.alive or live.kind != "interactive":
        return "the session is not a live interactive one"
    backend = session.term_backend or ""
    if termfocus.iterm_uuid_applies(session):
        return ""
    if backend != terminal.BACKEND_GHOSTTY:
        return f"ccc cannot type into a {backend} session" if backend else "no terminal recorded"
    seams = deps or bridge_target.default_deps()
    check = seams.incarnation(session, seams.ps_table(), int(live.pid or 0))
    if not check.ok:
        return f"terminal identity check failed: {check.reason or check.kind}"
    if not seams.input_channel():
        return "the drive helper (config term_open_cmd) was not found"
    if seams.input_guard() and not seams.draft_read():
        return "no draft check on Ghostty (config bridge_draft_read is off)"
    return ""


def _run_grab(args: argparse.Namespace) -> int:
    """``ccc park -g`` from the CLI: today's argv → :class:`GrabOptions` → :func:`grab`."""
    return grab(GrabOptions.from_args(args))


def grab(  # pylint: disable=too-many-locals,too-many-return-statements,too-many-statements
    opts: GrabOptions,
    *,
    frontmost: Frontmost | None = None,
    capture: Any = None,
    deps: BridgeDeps | None = None,
) -> int:
    """Global-chord mode (``ccc park -g``, the Karabiner q+p): panel over any tab.

    The shared core BOTH entry points run: the cold ``ccc park -g`` process
    (:func:`_run_grab`) and the resident panel server, which differ only in the two
    seams — *frontmost* (:class:`~command_center.peek.Frontmost`, the focus source) and
    *capture* (the panel itself, defaulting to
    :func:`~command_center.parkpanel.capture_prompt`; the server wraps it to ack the
    chord from its ``on_shown`` hook). Everything below — the attach decision, the
    account rule, arming, the retry lease, notify — is identical on both paths by
    construction.

    There is no shell process to count down in — the prompt is captured in the park
    panel over whatever tab is frontmost (resolved like the peek panel: tracked
    session first, tab cwd fallback).

    **Attach (the default over a live Claude session tab):** the prompt is parked
    ON that session — ``prompt`` + ``fire_at`` on its row, no new job — and at the
    reset the daemon delivers it INTO the session (typed into its tab; a resume tab
    with the prompt when the tab died). This is the "open the session with its AIM
    first, define the real prompt with qp" workflow; ``-N`` delivers immediately
    (:func:`_park_now`, through the paste guard; *deps* is its seam),
    ``-j/--new-job`` forces the detached-job behaviour instead. The focused tab maps to
    its session in any terminal (:func:`peek.focused_session`); a tracked tab whose
    recorded claude process no longer owns it (tp#3467 O7) is never attached to — the
    header says why and the prompt takes the detached path. Attaching needs an iTerm
    session row (delivery types into the tab; other terminals follow with the send port).

    **Detached (any other tab, a refused tab, or ``-j``):** an ARMED future job for the tab's repo
    and account; the daemon launches it as a NEW session in a new tab at the reset
    (``-N`` launches it immediately). Feedback goes through notify — Karabiner
    gives this process no terminal.

    **Latency:** the panel opens IMMEDIATELY (AppKit pre-warmed on a thread at
    entry) with a placeholder header; target resolution (osascript, store, usage)
    runs on a worker thread and fills the header — and the armed-prompt prefill —
    via the panel's poll timer while the user is already typing. An unusable reset
    time no longer refuses up front (the prompt is already being written): an
    attach target is armed for one retry lease (~15 min) instead, a detached one
    is saved as an UNARMED future job — the prompt is never lost.
    """
    from . import parkpanel, peek
    from .colors import short_folder
    from .models import short_id
    from .notify import notify

    parkpanel.warm_appkit()  # ~450 ms framework load overlaps the resolution below
    cfg = config.load_config()
    front = frontmost or peek.default_frontmost()
    # Resolved at CALL time, not bound as a default: the panel is the seam the server
    # replaces (and the test suite monkeypatches `parkpanel.capture_prompt`).
    capture_panel = capture or parkpanel.capture_prompt
    window = opts.window
    buffer_sec = opts.buffer_sec
    want_now = opts.now
    resolved: dict[str, object] = {}  # worker-thread output; read only after "ready"

    def _resolve_target() -> None:  # pylint: disable=too-many-locals  # one linear resolution pass
        # The focused tab's session, identity-checked (tp#3467 B7, O7): a tracked tab
        # whose recorded claude process no longer owns it is never attached to.
        with Store() as store:
            session, refused = peek.focused_session(store, front)
        attach = None
        live = None
        blocked = ""
        if session is not None and not session.draft and not opts.new_job:
            from .adapters.claude import ClaudeAdapter

            # The ONE registry read of the panel path: `-N` pastes into this LiveSession
            # (tp#1867 D6), so it never re-reads the registry to find it.
            live = next(
                (ls for ls in ClaudeAdapter().discover() if ls.session_id == session.session_id),
                None,
            )
            # Attach only where the bridge can deliver (tp#3397 B5): iTerm or Ghostty.
            blocked = _attach_blocker(session, live, deps)
            if live is not None and not blocked:
                attach = session
        cwd = session.cwd if session is not None and os.path.isdir(session.cwd or "") else ""
        if not cwd:
            cwd = front.cwd() or os.getcwd()
        config_dir = (
            session.config_dir if session is not None else ""
        ) or accounts.env_config_dir()
        label = accounts.effective_account_label(config_dir)
        now = int(time.time())
        fire_at = 0
        fire_missing = False
        if not want_now:
            fire_at_opt, _snapshot = _compute_fire(label, window, now, buffer_sec)
            if fire_at_opt is None:
                fire_missing = True
            else:
                fire_at = fire_at_opt
        prefill = ""
        if attach is not None and attach.fire_at and (attach.prompt or "").strip():
            # Second q+p over the same session: reopen the ARMED prompt for
            # editing — ⌘↵ then simply overwrites prompt + fire time on the row.
            prefill = (attach.prompt or "").strip()
        if attach is not None:
            target = f"→ session {short_id(attach.session_id)}"
            tail = "delivered into THIS session" + ("" if fire_at or fire_missing else " now")
        else:
            target = short_folder(cwd)
            tail = "daemon fires it in a new tab" if fire_at else "launches now in a new tab"
        if fire_missing:
            timing = f"⚠ no usable {window} reset"
            tail = "arms a ~15 min retry" if attach is not None else "saves UNARMED"
        else:
            timing = format_fire(fire_at, now) if fire_at else "immediately"
        if refused or blocked:  # the separate job is said out loud, with its reason
            tail = (
                f"{tail}  ·  ⚠ tab not attached: {refused}"
                if refused
                else f"{tail} as a separate job  ·  ⚠ not attached: {blocked}"
            )
        resolved.update(
            attach=attach,
            live=live if attach is not None else None,
            cwd=cwd,
            config_dir=config_dir,
            fire_at=fire_at,
            fire_missing=fire_missing,
            prefill=prefill,
            header=f"{target}  ·  {label}  ·  {timing}  ·  {tail}",
        )
        resolved["ready"] = True

    import threading

    worker = threading.Thread(target=_resolve_target, daemon=True, name="park-resolve")
    worker.start()

    initial = ""
    if opts.clipboard:
        initial = _clipboard_text()[0] or ""

    def _poll() -> tuple[str, str] | None:
        if not resolved.get("ready"):
            return None
        # A clipboard prefill (-c) outranks the armed-prompt prefill; typed text
        # outranks both (the panel never overwrites a non-empty editor).
        return str(resolved["header"]), ("" if initial else str(resolved["prefill"]))

    prompt = capture_panel("resolving target…", initial, poll=_poll)
    if not prompt:
        # Cancelled — the panel was the whole interaction, stay silent. The resolver is
        # still joined: in the resident panel server a cancel must not leave a thread
        # behind that finishes after the NEXT chord started (tp#70 D5b).
        worker.join(timeout=RESOLVE_JOIN_SEC)
        return 130
    worker.join(timeout=RESOLVE_JOIN_SEC)
    size_err = prompt_size_error(prompt)
    if size_err:
        notify("⏳ park failed", size_err, cfg.notify)
        print(size_err, file=sys.stderr)
        return 1
    if not resolved.get("ready"):
        # Resolution wedged (an osascript hang is the only known way): the typed
        # prompt must survive regardless — save it UNARMED for the ambient target.
        import uuid

        session_id = str(uuid.uuid4())
        with Store() as store:
            parked = store.create_draft(
                session_id,
                os.getcwd(),
                _derive_aim(opts.aim, prompt),
                prompt=prompt,
                config_dir=accounts.env_config_dir(),
            )
        accounts.grant_registration_trust(parked.config_dir, parked.cwd)  # tp#1512
        message = f"target resolution timed out — saved UNARMED as job {short_id(session_id)}"
        notify("⏳ park saved unarmed", message, cfg.notify)
        print(f"warning: {message}", file=sys.stderr)
        return 1

    from .models import Session as _Session

    attach_obj = resolved["attach"]
    attach = attach_obj if isinstance(attach_obj, _Session) else None
    cwd = str(resolved["cwd"])
    config_dir = str(resolved["config_dir"])
    fire_at = int(resolved["fire_at"])  # type: ignore[call-overload]
    fire_missing = bool(resolved["fire_missing"])
    now = int(time.time())
    if fire_missing and attach is not None:
        # Arm one retry lease instead of refusing after the typing effort: the
        # hooks/claim-fire see it, and the daemon delivers when the lease is due.
        fire_at = now + FIRE_RETRY_SEC

    if attach is not None:
        if not fire_at:  # -N: deliver straight into the live session's tab
            return _park_now(cfg, attach, resolved.get("live"), prompt, now, deps)
        with Store() as store:
            store.update_fields(
                attach.session_id,
                prompt=prompt,
                fire_at=fire_at,
                # "" on the retry lease: the fire time has no window provenance, so
                # the daemon's postpone check must not consult one.
                fire_window=("" if fire_missing else window),
                # A re-armed prompt starts a new hold (tp#1867): no inherited hold time.
                prompt_held_since=0,
                prompt_held_notice_at=0,
            )
        done = f"for session {short_id(attach.session_id)} — {format_fire(fire_at, now)}"
        notify("⏳ prompt parked", done, cfg.notify)
        print(f"parked {done}")
        return 0

    import uuid

    session_id = str(uuid.uuid4())
    with Store() as store:
        parked = store.create_draft(
            session_id,
            cwd,
            _derive_aim(opts.aim, prompt),
            prompt=prompt,
            config_dir=config_dir,
            fire_at=fire_at,
            fire_window=(window if fire_at else ""),
        )
    accounts.grant_registration_trust(parked.config_dir, parked.cwd)  # tp#1512
    if cfg.future_files:
        from .spawn import spawn_ccc

        spawn_ccc(["sync-future"])  # mirror the row; deliberately NO score-aim spawn
    if fire_missing:
        message = (
            f"{short_id(session_id)} {short_folder(cwd)} — saved UNARMED (no usable "
            f"{window} reset); start it with ccc start-job {session_id}"
        )
        notify("⏳ prompt parked (not armed)", message, cfg.notify)
        print(f"parked {message}")
        return 0
    if not fire_at:
        launched = terminal.start_job_in_new_tab(session_id, auto=True)
        outcome = "launched in a new tab" if launched else "saved — start it with ccc start-job"
        notify(
            "⏳ prompt parked",
            f"{short_id(session_id)} {short_folder(cwd)} — {outcome}",
            cfg.notify,
        )
        print(f"parked {short_id(session_id)} ({cwd}) — {outcome}")
        return 0
    done = f"{short_id(session_id)} {short_folder(cwd)} — {format_fire(fire_at, now)}"
    notify("⏳ prompt parked", done, cfg.notify)
    print(f"parked: {done}")
    return 0


#: Refusals that mean the session left (not live any more) between the panel and the paste.
_NOT_LIVE_CODES = frozenset({"not_running", "background", "account_conflict"})


def _park_now(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-return-statements  # one exit per D3 outcome
    cfg: config.Config,
    attach: Session,
    live: object,
    prompt: str,
    now: int,
    deps: BridgeDeps | None,
) -> int:
    """``ccc park -g -N`` over a live session: paste *prompt* into its tab NOW (tp#1867 D6).

    Through :func:`bridge_target.guarded_paste` with the typing guard OFF (the target is
    the focused tab the chord was just pressed in) and the resolver's *live* (the one
    registry read of the panel path; :func:`bridge_target.find_live` only when it carries
    none). Per outcome: sent → exit 0; HELD (a draft in the box, the box not drawn yet,
    another delivery holds the tab) → the prompt is parked on the row with the daemon's
    hold lease, ``prompt_held_since`` / ``prompt_held_notice_at = now`` (the daemon's
    first held pass stays silent), notice "<why> — prompt parked, retrying at HH:MM",
    exit 0; ``partial`` (pasted, Return not sent) → exit 1 "press Return", NOT re-parked;
    anything else → exit 1, as before. Never the prompt's text in a message.
    """
    from . import bridge_target
    from .input_ledger import LedgerSpec
    from .models import LiveSession as _LiveSession
    from .models import short_id
    from .notify import notify

    paste_deps = deps or bridge_target.default_deps()
    short = short_id(attach.session_id).strip()
    target: _LiveSession | None = live if isinstance(live, _LiveSession) else None
    if target is None:
        target = bridge_target.find_live(paste_deps, attach.session_id)
    if not bridge_target.is_live(target):
        return _park_now_failed(cfg, f"session {short} is no longer live — prompt not delivered")
    # _park_now is reached only from the park panel (grab): the text is the user's own.
    ledger = LedgerSpec("park_now", "user")
    result = bridge_target.guarded_paste(
        paste_deps, target, prompt, ledger=ledger, typing_guard=False
    )
    code = result.refusal
    if result.held:
        lease = config.hold_lease(cfg, now)
        with Store() as store:
            store.update_fields(
                attach.session_id,
                prompt=prompt,
                fire_at=lease,
                fire_window="",  # a retry lease has no window provenance
                prompt_held_since=now,
                prompt_held_notice_at=now,
            )
        retry = time.strftime("%H:%M", time.localtime(lease))
        message = (
            f"{bridge_target.held_notice(code, result.data, short)} — prompt parked, "
            f"retrying at {retry}"
        )
        notify("⏳ prompt held", message, cfg.notify)
        print(message)
        return 0
    if code in _NOT_LIVE_CODES:
        return _park_now_failed(
            cfg, f"session {short} is no longer live ({code}) — prompt not delivered"
        )
    if code:
        return _park_now_failed(cfg, f"could not type into session {short}'s tab ({code})")
    if result.state == "sent":
        message = f"delivered into session {short}"
        notify("⏳ prompt delivered", message, cfg.notify)
        print(message)
        return 0
    if result.state == "partial":
        # The paste went out, its Return did not: the prompt sits in the box. Not
        # re-parked — a later paste would hold on it forever or deliver it twice.
        return _park_now_failed(
            cfg,
            f"prompt pasted but not submitted in {short} — press Return in that tab",
            title="⏳ prompt not submitted",
        )
    return _park_now_failed(cfg, f"could not type into session {short}'s tab")


def _park_now_failed(cfg: config.Config, message: str, *, title: str = "⏳ park failed") -> int:
    """Notify + stderr for a ``-g -N`` paste that did not deliver; exit 1."""
    from .notify import notify

    notify(title, message, cfg.notify)
    print(f"error: {message}", file=sys.stderr)
    return 1
