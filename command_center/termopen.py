#!/usr/bin/env python3
"""The ``launcher = "term-open"`` rung: open a tab through an external launcher command.

ccc carries no terminal-specific code for this rung. It runs the configured command
(config ``term_open_cmd``, default ``term-open``) with ``open -j`` and reads ONE JSON line
back — the term-open contract:

``{"version", "verb", "terminal", "outcome", "tty", "term_id", "request_id", "detail"}``

with ``outcome`` ``created`` | ``refused`` | ``uncertain`` (exit 0 / 3 / 4; 2 = usage or
config error). ``terminal`` names the backend that actually got the surface, a fallback
terminal included. ccc passes its own ``request_id`` (``-r``); the launcher sets
``TERM_OPEN_ID=<request_id>`` in the new surface, which the session's hooks record
(:mod:`command_center.hooks`). Any launcher that speaks this contract works.

Classification (:func:`classify`) is fail-safe in ONE direction only: a result is
``refused`` (another rung may run) only on positive evidence that nothing was opened — the
launcher said ``refused``, exited 2/3, or could not be started. Everything else that is
not a well-formed ``created`` reply for OUR request id (a timeout, an unreadable reply, an
unknown outcome) is ``uncertain``: the tab may exist, so nothing launches a second time.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

#: The config ``launcher`` value and the rung name ``ccc open-job -j`` reports.
LAUNCHER = "term-open"
#: The default launcher command (config ``term_open_cmd``), looked up on PATH.
DEFAULT_CMD = "term-open"

#: :class:`OpenResult` outcomes (the launcher's own words).
CREATED = "created"
REFUSED = "refused"
UNCERTAIN = "uncertain"

#: The launcher's exit codes that mean "nothing was opened": usage/config error, refused.
_REFUSAL_EXITS = frozenset({2, 3})
#: Extra seconds the ``subprocess`` bound adds on top of the open timeout handed to the
#: launcher (``TERM_OPEN_TIMEOUT_S``): its own fallback attempt and process start.
GRACE_S = 15.0
#: The launcher's environment knob for its open timeout.
TIMEOUT_ENV = "TERM_OPEN_TIMEOUT_S"
#: What a request id may look like (the launcher refuses anything else).
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

#: The launcher's terminal names → ccc's backend vocabulary (``iterm`` / ``ghostty`` /
#: ``terminal`` / ``tmux``). Unknown names pass through lower-cased.
_BACKEND_ALIASES = {"iterm2": "iterm", "iterm": "iterm", "terminal.app": "terminal"}


def normalize_backend(name: str) -> str:
    """The launcher's terminal *name* in ccc's backend vocabulary (``iterm2`` → ``iterm``)."""
    key = str(name or "").strip().lower()
    return _BACKEND_ALIASES.get(key, key)


def valid_request_id(value: str) -> bool:
    """True when *value* is a request id the launcher accepts (and ``TERM_OPEN_ID`` holds)."""
    return bool(_REQUEST_ID_RE.match(value or ""))


@dataclass(frozen=True)
class OpenResult:
    """One launch through the launcher: ``outcome`` plus what it read back.

    ``backend`` is the terminal that got the surface (ccc's vocabulary, ``""`` unknown),
    ``tty`` its device, ``term_id`` the terminal's own id, ``request_id`` the id ccc sent
    (``TERM_OPEN_ID`` in the surface) and ``detail`` why, for diagnostics.
    """

    outcome: str
    backend: str = ""
    tty: str = ""
    term_id: str = ""
    request_id: str = ""
    detail: str = ""


def command_argv(cmd: str) -> list[str] | None:
    """*cmd* (config ``term_open_cmd``) split into argv with its program resolved, or
    ``None`` when it is empty, unparsable or not found."""
    try:
        argv = shlex.split(cmd or "")
    except ValueError:
        return None
    if not argv:
        return None
    program = argv[0]
    if os.sep in program:
        return argv if os.access(program, os.X_OK) else None
    found = shutil.which(program)
    return [found, *argv[1:]] if found else None


def configured_cmd() -> str:
    """The config ``term_open_cmd`` (``term-open`` when unset or blank)."""
    from . import config  # local import: this module is used by lightweight CLI paths

    raw = str(getattr(config.load_config(), "term_open_cmd", DEFAULT_CMD) or "").strip()
    return raw or DEFAULT_CMD


def available(cmd: str | None = None) -> bool:
    """True when the launcher command (*cmd*, default the configured one) resolves."""
    return command_argv(configured_cmd() if cmd is None else cmd) is not None


def _last_json_line(stdout: str) -> dict[str, object] | None:
    """The last stdout line that parses as a JSON object, else ``None``."""
    for line in reversed(str(stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            return None
        return doc if isinstance(doc, dict) else None
    return None


def classify(returncode: int, stdout: str, stderr: str, request_id: str) -> OpenResult:
    """The :class:`OpenResult` of one finished launcher run (see the module docstring)."""
    doc = _last_json_line(stdout)
    err = " ".join(str(stderr or "").split())[:300]
    if doc is None:
        if returncode in _REFUSAL_EXITS:
            return OpenResult(
                REFUSED, request_id=request_id, detail=err or f"exit {returncode}, no reply"
            )
        return OpenResult(
            UNCERTAIN,
            request_id=request_id,
            detail=f"exit {returncode} without a JSON reply" + (f": {err}" if err else ""),
        )
    outcome = str(doc.get("outcome") or "")
    detail = str(doc.get("detail") or "") or err
    facts = {
        "backend": normalize_backend(str(doc.get("terminal") or "")),
        "tty": str(doc.get("tty") or ""),
        "term_id": str(doc.get("term_id") or ""),
        "request_id": request_id,
    }
    if outcome == REFUSED or (outcome == "error" and returncode in _REFUSAL_EXITS):
        return OpenResult(REFUSED, detail=detail or f"exit {returncode}", **facts)
    if outcome == CREATED:
        echoed = str(doc.get("request_id") or "")
        if echoed != request_id:
            return OpenResult(
                UNCERTAIN, detail=f"reply names request {echoed!r}, not ours", **facts
            )
        return OpenResult(CREATED, detail=detail, **facts)
    if outcome != UNCERTAIN:
        detail = f"unexpected outcome {outcome!r}" + (f": {detail}" if detail else "")
    return OpenResult(UNCERTAIN, detail=detail, **facts)


def open_tab(
    command: str,
    *,
    timeout: float,
    cwd: str = "",
    env: Sequence[str] = (),
    cmd: str | None = None,
    request_id: str = "",
) -> OpenResult:
    """Open a tab running *command* (an already shell-quoted program) via the launcher.

    ``<cmd> open -j -r <request_id> [-d cwd] [-e KEY=VAL]… -c <command>``; *timeout* is
    handed to the launcher (:data:`TIMEOUT_ENV`) and bounds the run plus :data:`GRACE_S`.
    A launcher that cannot be found or started is ``refused`` (nothing ran); a run that
    outlives its bound is ``uncertain`` (it may have opened the tab).
    """
    rid = request_id or uuid.uuid4().hex
    argv = command_argv(configured_cmd() if cmd is None else cmd)
    if argv is None:
        return OpenResult(
            REFUSED, request_id=rid, detail=f"launcher {cmd or configured_cmd()!r} not found"
        )
    full = [*argv, "open", "-j", "-r", rid]
    if cwd:
        full += ["-d", cwd]
    for line in env:
        full += ["-e", line]
    if command:
        full += ["-c", command]
    bound = max(1, int(timeout))
    child_env = {**os.environ, TIMEOUT_ENV: str(bound)}
    try:
        done = subprocess.run(
            full,
            capture_output=True,
            text=True,
            timeout=bound + GRACE_S,
            env=child_env,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return OpenResult(
            UNCERTAIN, request_id=rid, detail=f"no reply within {bound + GRACE_S:g} s"
        )
    except OSError as exc:
        return OpenResult(REFUSED, request_id=rid, detail=f"cannot start the launcher: {exc}")
    return classify(done.returncode, done.stdout, done.stderr, rid)


# --------------------------------------------------------------------------- #
# Driving an existing tab: input / keys / close (tp#3467 B9)
# --------------------------------------------------------------------------- #
#: :class:`DriveResult` outcomes, the launcher's words for a verb aimed at an existing tab.
DELIVERED = "delivered"
PARTIAL = "partial"
#: The launcher's success word for ``close`` (``input`` / ``keys`` say ``delivered``).
OK = "ok"
#: The launcher's exit code for "some of it went out" (``input``: the paste without Enter).
_PARTIAL_EXIT = 5
#: Bound on one ``close`` / ``color`` run (the launcher's own AppleScript bound for these
#: verbs is 10 s). ``input`` / ``keys`` wait longer: :func:`drive_bound`.
DRIVE_TIMEOUT_S = 20.0
#: The launcher's environment knob for its ``input`` / ``keys`` AppleScript bound.
DRIVE_TIMEOUT_ENV = "TERM_OPEN_DRIVE_TIMEOUT_S"
#: The launcher's ``input`` / ``keys`` bound when :data:`DRIVE_TIMEOUT_ENV` is unset or bad.
LAUNCHER_DRIVE_TIMEOUT_S = 30.0
#: The launcher's ceiling for :data:`DRIVE_TIMEOUT_ENV`.
LAUNCHER_DRIVE_TIMEOUT_MAX_S = 60.0
#: Extra seconds ccc waits on top of the launcher's own ``input`` / ``keys`` bound, so the
#: launcher's clean timeout verdict (``refused`` before acting) arrives before ccc's kill.
DRIVE_GRACE_S = 15.0


def drive_bound() -> float:
    """The ``subprocess`` bound on one ``input`` run: the launcher's drive bound plus
    :data:`DRIVE_GRACE_S`.

    The launcher's bound is :data:`DRIVE_TIMEOUT_ENV` when it is a positive number (at most
    :data:`LAUNCHER_DRIVE_TIMEOUT_MAX_S`), else :data:`LAUNCHER_DRIVE_TIMEOUT_S`: the same
    parsing as the launcher's own, so both read one knob.
    """
    raw = os.environ.get(DRIVE_TIMEOUT_ENV, "").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    launcher = min(value, LAUNCHER_DRIVE_TIMEOUT_MAX_S) if value > 0 else LAUNCHER_DRIVE_TIMEOUT_S
    return launcher + DRIVE_GRACE_S


@dataclass(frozen=True)
class DriveResult:
    """One ``input`` / ``keys`` / ``close`` run: ``outcome`` plus why, for diagnostics.

    ``delivered`` (all of it went out; ``close``: the tab closed), ``partial`` (some of it
    went out: never retransmit), ``refused`` (provably nothing went out) or ``uncertain``
    (a timeout or an unreadable reply: something may have gone out, never retransmit).
    """

    outcome: str
    detail: str = ""


def classify_drive(returncode: int, stdout: str, stderr: str) -> DriveResult:
    """The :class:`DriveResult` of one finished drive verb.

    Fail-safe in one direction, as :func:`classify`: ``refused`` only on positive evidence
    (the reply says so, or exit 2/3); ``delivered`` only on exit 0 with a ``delivered`` /
    ``ok`` reply; exit 5 or a ``partial`` reply is ``partial``; anything else is
    ``uncertain``.
    """
    doc = _last_json_line(stdout)
    err = " ".join(str(stderr or "").split())[:300]
    outcome = str(doc.get("outcome") or "") if doc is not None else ""
    detail = (str(doc.get("detail") or "") if doc is not None else "") or err
    if returncode == 0 and outcome in (DELIVERED, OK):
        return DriveResult(DELIVERED, detail)
    if returncode == _PARTIAL_EXIT or outcome == PARTIAL:
        return DriveResult(PARTIAL, detail or "partial delivery")
    if outcome == REFUSED or (returncode in _REFUSAL_EXITS and outcome in ("", "error")):
        return DriveResult(REFUSED, detail or f"exit {returncode}")
    return DriveResult(UNCERTAIN, detail or f"exit {returncode}, outcome {outcome!r}")


def drive(
    verb: str,
    tty: str,
    backend: str,
    extra: Sequence[str] = (),
    *,
    stdin_text: str | None = None,
    timeout: float = DRIVE_TIMEOUT_S,
    cmd: str | None = None,
) -> DriveResult:
    """Run ``<cmd> <verb> -j -T <tty> [-b <backend>] <extra>…`` and classify the reply.

    *stdin_text* is the only way text reaches the launcher (never argv: an argv message is
    readable by every ``ps`` on the machine). A launcher that cannot be found or started
    is ``refused``; a run that outlives *timeout* is ``uncertain``.
    """
    argv = command_argv(configured_cmd() if cmd is None else cmd)
    if argv is None:
        return DriveResult(REFUSED, f"launcher {cmd or configured_cmd()!r} not found")
    full = [*argv, verb, "-j", "-T", tty]
    if backend:
        full += ["-b", backend]
    full += list(extra)
    try:
        done = subprocess.run(
            full,
            input=stdin_text if stdin_text is not None else None,
            stdin=None if stdin_text is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return DriveResult(UNCERTAIN, f"no reply within {timeout:g} s")
    except OSError as exc:
        return DriveResult(REFUSED, f"cannot start the launcher: {exc}")
    return classify_drive(done.returncode, done.stdout, done.stderr)


def send_input(
    tty: str, backend: str, text: str, *, submit: bool = True, cmd: str | None = None
) -> DriveResult:
    """Paste *text* (on stdin) into the terminal on *tty*, then Enter unless not *submit*."""
    if not text:
        return DriveResult(REFUSED, "empty text")
    extra = [] if submit else ["-n"]
    return drive("input", tty, backend, extra, stdin_text=text, timeout=drive_bound(), cmd=cmd)


def send_keys(
    tty: str, backend: str, keys: Sequence[str], *, delay: float, cmd: str | None = None
) -> DriveResult:
    """Send the key tokens *keys* (``terminal.key_payloads`` vocabulary) to *tty*.

    The bound (:func:`drive_bound`) grows with the waits and the per-key *delay* so a long
    picker sequence is not cut off as ``uncertain``.
    """
    waits = sum(float(k[5:]) for k in keys if k.startswith("wait:"))
    bound = drive_bound() + waits + delay * len(keys)
    extra = ["-D", f"{delay:g}", "--", *keys]
    return drive("keys", tty, backend, extra, timeout=bound, cmd=cmd)


def close_tab(tty: str, backend: str, *, cmd: str | None = None) -> DriveResult:
    """Close the terminal on *tty* (only that terminal: a sibling split survives)."""
    return drive("close", tty, backend, cmd=cmd)


# --------------------------------------------------------------------------- #
# Which terminal the launcher drives (tp#3467 B8d)
# --------------------------------------------------------------------------- #
#: Bound on one ``probe`` run (the launcher checks the app and its Automation grant).
PROBE_TIMEOUT_S = 20.0


def probe_backend(*, cmd: str | None = None, timeout: float = PROBE_TIMEOUT_S) -> str:
    """The terminal the launcher drives, from ``<cmd> probe -j``: its ``terminal`` field in
    ccc's vocabulary (``ghostty`` / ``iterm`` / ``terminal`` / …), or ``""`` when the
    launcher is missing, fails, times out or names no terminal.

    Only an exit-0 reply with ``outcome`` ``ok`` counts: a launcher that reports its
    terminal unreachable is ``""`` too, so no caller guesses a backend from a failed probe.
    """
    argv = command_argv(configured_cmd() if cmd is None else cmd)
    if argv is None:
        return ""
    try:
        done = subprocess.run(
            [*argv, "probe", "-j"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    doc = _last_json_line(done.stdout)
    if done.returncode != 0 or doc is None or doc.get("outcome") != OK:
        return ""
    return normalize_backend(str(doc.get("terminal") or ""))
