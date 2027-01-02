#!/usr/bin/env python3
"""May this session go on, on that account? Asked right before it is resumed or gets input.

A session whose last answer had at most :data:`SMALL_TOKENS` tokens may always go on. A
larger one only when the gate (:mod:`.cold_gate`) says that its prompt cache is warm on the
TARGET account: a cold one re-reads its whole context at full price. ``go`` goes on,
``cold``, ``unmeasured`` and ``no-answer`` do not: then a new session takes the work over.

A person goes on all the same, and only with a proof (:func:`wanted`): one key pressed on the
terminal after the line with the tokens, or the mark that a click left for one use. That a
program has a terminal is no proof.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import contextlib
import json
import os
import select
import shlex
import stat
import termios
import tty
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from . import accounts, cold_gate, config, hooks, quota
from .models import now_ms

SMALL_TOKENS = 100_000
GATE_SEC = 10.0
KEY_SEC = 60.0
MARK_MS = 120 * 1000
GO, COLD, UNMEASURED, NO_ANSWER = "go", "cold", "unmeasured", "no-answer"
START_JOB, RESUME_JOB = "start-job", "resume-job"
_CHUNK = 1 << 20
_COUNTED = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


class Seen(NamedTuple):
    """The answer, with the tokens of the last answer (``None`` = cannot be read)."""

    says: str
    tokens: int | None = None
    why: str = ""

    @property
    def go(self) -> bool:
        """True only when the session may go on."""
        return self.says == GO

    def words(self) -> str:
        """Why it may not go on, for a person."""
        size = "unknown size" if self.tokens is None else f"{self.tokens:,} tokens"
        reason = {
            COLD: "its cache is cold on that account, all of it would be read again at full price",
            UNMEASURED: "its size cannot be read and its cache is cold",
        }.get(self.says, f"nobody can tell whether its cache is warm ({self.why})")
        return f"{size}: {reason}"


def last_tokens(transcript: Path) -> int | None:
    """The tokens of the last answer on the main chain; 0 = it has not answered yet, ``None``
    = the file cannot be read or its last answer names no figure. Read from the end."""
    try:
        with open(transcript, "rb") as src:
            start = src.seek(0, os.SEEK_END)
            rest = b""
            while start > 0:
                size = min(_CHUNK, start)
                start -= size
                src.seek(start)
                lines = (src.read(size) + rest).split(b"\n")
                rest = lines.pop(0) if start else b""
                for line in reversed(lines):
                    if b'"assistant"' not in line:
                        continue
                    found = _tokens_of(line)
                    if found != 0:
                        return found
    except OSError:
        return None
    return 0


def _tokens_of(line: bytes) -> int | None:
    """The tokens of one line: 0 = no answer of a model, ``None`` = one without a figure."""
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if not isinstance(row, dict) or row.get("type") != "assistant" or row.get("isSidechain"):
        return 0
    message = row.get("message")
    if not isinstance(message, dict):
        return None
    if row.get("isApiErrorMessage") or message.get("model") == "<synthetic>":
        return 0
    usage = message.get("usage")
    figures = [usage.get(name) or 0 for name in _COUNTED] if isinstance(usage, dict) else []
    total = sum(f for f in figures if isinstance(f, int))
    return total or None


def may_go_on(session: str, config_dir: str, transcript: Path) -> Seen:
    """May *session* go on under *config_dir* (``""`` = the default account)?"""
    tokens = last_tokens(transcript)
    if tokens is not None and tokens <= SMALL_TOKENS:
        return Seen(GO, tokens)
    account = config_dir or str(accounts.default_config_dir())
    answer = cold_gate.ask(session, account, timeout=GATE_SEC)
    if answer.start:
        return Seen(GO, tokens)
    if answer.code == cold_gate.COLD:
        return Seen(COLD if tokens is not None else UNMEASURED, tokens)
    return Seen(NO_ANSWER, tokens, answer.why or "no network")


def relay_script() -> Path | None:
    """The program that hands a session's work to a new one: beside the gate, if it is there."""
    script = cold_gate.script_path().with_name("cc-relay.py")
    return script if script.is_file() else None


def other_ways(session: str, config_dir: str) -> str:
    """The lines a person can type instead."""
    script = relay_script()
    lines = []
    if script is not None:
        label = accounts.account_label(config_dir)
        line = f"{shlex.quote(str(script))} -R {session}" + (f" -t {label}" if label else "")
        lines.append(f"  in a new session: {line}")
    return "\n".join([*lines, f"  in the old one:   ccc resume {session}"])


# ------------------------------------------------------------------ the proof


def _marks() -> Path:
    return Path.home() / ".local" / "state" / "ccc-core" / "wanted"


def _clicked(session: str, form: str) -> bool:
    """Take the mark of a click: ours, private, no link, for this session and form, fresh."""
    mark = _marks() / f"{session}.{form}"
    taken = mark.with_name(f".{uuid.uuid4().hex}")
    try:
        os.rename(mark, taken)  # one use: only one caller gets it
    except OSError:
        return False
    try:
        fd = os.open(taken, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as src:
            info = os.fstat(src.fileno())
            doc = json.loads(src.read(4096))
        age = now_ms() - int(doc["at"])
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and (doc["version"], doc["session"], doc["form"]) == (1, session, form)
            and 0 <= age <= MARK_MS
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(taken)


def _key(line: str) -> bool:
    """Show *line* on the controlling terminal and wait for ``y``; what was typed before does
    not count. False without a terminal or when this process is not in its foreground."""
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        if os.tcgetpgrp(fd) != os.getpgrp():
            return False
        before = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd, termios.TCSAFLUSH)
            os.write(fd, f"{line}\n  y = yes, within {KEY_SEC:g} s: ".encode())
            ready, _, _ = select.select([fd], [], [], KEY_SEC)
            pressed = os.read(fd, 1) if ready else b""
            os.write(fd, b"\n")
        finally:
            termios.tcsetattr(fd, termios.TCSAFLUSH, before)
        return pressed in (b"y", b"Y")
    except (OSError, termios.error):
        return False
    finally:
        os.close(fd)


def wanted(session: str, form: str, line: str) -> bool:
    """Is there proof that a person wants *line*? A click's mark first, then one key."""
    proof = "click" if _clicked(session, form) else "key" if _key(line) else ""
    if proof:
        hooks._log_event(session, "wanted", f"{form}: {proof}")  # pylint: disable=protected-access
    return bool(proof)


# ------------------------------------------------------------------ account and warmth


class Ruling(NamedTuple):
    """Where a start goes: the account folder, or the ``refusal`` with its ``code``."""

    config_dir: str
    note: str = ""
    code: str = ""
    refusal: str = ""


def rule(  # pylint: disable=too-many-arguments
    session: str,
    form: str,
    named: str,
    *,
    transcript: Path | None,
    cannot_move: Callable[[str], str],
    attended: bool = True,
) -> Ruling:
    """The account and the warmth of a start, right before it happens.

    *named* is the account folder a job or a caller names. When that account is full and
    another has room, the other one is taken, unless ``cannot_move(folder)`` says why not.
    With a *transcript* the session is then asked for on that account. Only a proof keeps
    the full account or wakes the cold session; not *attended* asks for none.
    """
    label = accounts.account_label(named)
    other = quota.instead_of_full(label) if label else ""
    target = str(config.claude_config_dirs()[other]) if other else ""
    note = ""
    if target:
        stuck = cannot_move(target)
        if stuck:
            note, target = f"account {label} is full, but {stuck}: it stays on {label}", ""
    account = target or named
    seen = Seen(GO) if transcript is None else may_go_on(session, account, transcript)
    if seen.go and not target:
        return Ruling(named, note)
    full = f"account {label} is full, {other} has room" if target else ""
    cold = "" if seen.go else f"session {session[:8]}, {seen.words()}"
    line = (
        f"{'; '.join(filter(None, (full, cold)))}\n{other_ways(session, account) if cold else ''}"
    )
    ask = f"{line.rstrip()}\nGo on {f'with {label} ' if target else ''}all the same?"
    if attended and wanted(session, form, ask):
        return Ruling(named, f"{full or cold}: {label or 'this account'} all the same, as wanted")
    if seen.go:
        return Ruling(target, f"{full}: started on {other}")
    return Ruling(named, code=seen.says, refusal=line.rstrip())
