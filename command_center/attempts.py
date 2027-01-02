#!/usr/bin/env python3
"""What was asked for and may have happened: one receipt for each session.

A tab that was asked for, or a process that was ended for a change of account, may be there
although nobody heard the answer. So each such step is on file BEFORE it is done:
``app_home()/attempts/<session>.json`` (folder 0700, files 0600), changed under
``<session>.lock`` and put in place whole. A second program reads and writes the same form::

    {"version": 1, "session", "kind": "open|resume|change|relay", "request", "by": "old|new",
     "at": MS, "step": "asked|ending|typing|done|refused|uncertain", "account": FOLDER,
     "process": "PID:START", "terminal": ID, "detail": WORDS}

* ``at`` is when this step was written.
* An attempt is OPEN while its step is neither ``done`` nor ``refused``; an open one of any
  kind keeps every other of the session away. A file that cannot be read counts as open.
* :func:`take` first looks whether an open one is settled: what it asked for is there
  (:func:`happened`) -> ``done``; it is from before the machine started, or from the time
  before a process was ended -> ``refused``.
* A fault of the disk never stops a start: the attempt is then not on file (``stored``).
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
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from . import config
from .models import now_ms

VERSION = 1
OPEN, RESUME, CHANGE, RELAY = "open", "resume", "change", "relay"
ASKED, ENDING, TYPING = "asked", "ending", "typing"
DONE, REFUSED, UNCERTAIN = "done", "refused", "uncertain"
KINDS = (OPEN, RESUME, CHANGE, RELAY)
STEPS = (ASKED, ENDING, TYPING, DONE, REFUSED, UNCERTAIN)
BY_OLD = "old"

LOCK_WAIT_SEC = 3.0
KEEP_MS = 7 * 86400 * 1000
#: A job whose tab has not claimed it after this long may be asked for again: the claim on
#: the job keeps a tab that comes late from starting it twice.
OPEN_WAIT_MS = 120 * 1000
#: An account change that is ending a process is left alone this long (its waits together).
ENDING_WAIT_MS = 120 * 1000

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


@dataclass(frozen=True)
class Attempt:  # pylint: disable=too-many-instance-attributes  # the fields of the file
    """One receipt, its fields as in the file."""

    session: str
    kind: str
    request: str
    at: int
    step: str
    by: str = BY_OLD
    account: str = ""
    process: str = ""
    terminal: str = ""
    detail: str = ""
    version: int = VERSION

    @property
    def open(self) -> bool:
        """True while nobody knows that it is done or refused."""
        return self.step not in (DONE, REFUSED)


class _Busy(Exception):
    """Somebody else holds the lock of this session."""


def folder() -> Path:
    """Where the receipts are."""
    return config.app_home() / "attempts"


def _path(session: str) -> Path | None:
    return folder() / f"{session}.json" if _SAFE_ID.fullmatch(session) else None


@contextlib.contextmanager
def _locked(session: str, wait: float | None = None) -> Iterator[None]:
    place = folder()
    place.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(place / f"{session}.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        end = time.monotonic() + (LOCK_WAIT_SEC if wait is None else wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= end:
                    raise _Busy from exc
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _unreadable(session: str, why: str) -> Attempt:
    return Attempt(session, "", "", 0, UNCERTAIN, detail=why)


def read(session: str) -> Attempt | None:
    """The receipt of *session*, ``None`` without one. One that cannot be read, or is of
    another version, comes back as an open one without a kind."""
    path = _path(session)
    if path is None:
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return _unreadable(session, f"{path} cannot be read")
    words = ("request", "by", "account", "process", "terminal", "detail")
    if (
        not isinstance(doc, dict)
        or (doc.get("version"), doc.get("session")) != (VERSION, session)
        or doc.get("kind") not in KINDS
        or doc.get("step") not in STEPS
        or not isinstance(doc.get("at"), int)
    ):
        return _unreadable(session, f"{path} is not of a form known here")
    facts: dict[str, Any] = {name: str(doc.get(name) or "") for name in words}
    return Attempt(session=session, kind=doc["kind"], at=doc["at"], step=doc["step"], **facts)


def _write(attempt: Attempt) -> None:
    path = _path(attempt.session)
    assert path is not None
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{attempt.session[:8]}-")  # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(asdict(attempt), out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def _started_ms() -> int:
    """When the machine started, 0 when that cannot be told."""
    try:
        said = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    found = re.search(r"\bsec = (\d+)", said)
    return int(found.group(1)) * 1000 if found else 0


def happened(attempt: Attempt) -> bool:
    """Is there proof that what *attempt* asked for is there? Looks only."""
    from .adapters.claude import ClaudeAdapter  # pylint: disable=import-outside-toplevel
    from .livestatus import find_transcript  # pylint: disable=import-outside-toplevel
    from .store import Store  # pylint: disable=import-outside-toplevel

    with Store() as store:
        row = store.get(attempt.session)
    if attempt.kind == OPEN:
        return row is not None and not row.draft
    if attempt.kind == RELAY:
        return row is not None and bool(row.handed_off_to)
    if attempt.step != ENDING and any(
        live.session_id == attempt.session and live.alive for live in ClaudeAdapter().discover()
    ):
        return True
    if attempt.step == ENDING:
        return False
    # It ran meanwhile and is closed again: only a session that runs writes its transcript.
    homes = [Path(home) / "projects" for home in config.claude_config_dirs().values()]
    found = find_transcript(homes, row.cwd if row is not None else "", attempt.session)
    try:
        return found is not None and int(found.stat().st_mtime * 1000) > attempt.at
    except OSError:
        return False


def _settled(attempt: Attempt, proof: Callable[[Attempt], bool]) -> str:
    """``done`` or ``refused`` when that can be told now, else ``""``."""
    if not attempt.kind:
        return ""
    if proof(attempt):
        return DONE
    if attempt.at < _started_ms():
        return REFUSED
    age = now_ms() - attempt.at
    if attempt.kind == OPEN and age > OPEN_WAIT_MS:
        return REFUSED
    # Nothing was typed yet: the process runs on, or the session can be resumed.
    if attempt.step == ENDING and age > ENDING_WAIT_MS:
        return REFUSED
    return ""


def _sweep(mine: str) -> None:
    """Take away what has been settled for a week, each under the lock of its session: a
    new one may be written right now. The caller holds the lock of *mine*."""
    old = time.time() - KEEP_MS / 1000
    for path in folder().glob("*.json"):
        try:
            if path.stem == mine or path.stat().st_mtime >= old:
                continue
            with _locked(path.stem, 0.0):
                held = read(path.stem)
                if held is not None and not held.open and path.stat().st_mtime < old:
                    path.unlink()
        except (_Busy, OSError):
            continue


def take(  # pylint: disable=too-many-arguments
    session: str,
    kind: str,
    account: str = "",
    *,
    first: str = ASKED,
    process: str = "",
    terminal: str = "",
    proof: Callable[[Attempt], bool] = happened,
    again: bool = False,
) -> tuple[bool, Attempt]:
    """``(True, mine)`` with the new attempt on file, or ``(False, open)`` with the open one
    in the way. *again*: an open one does not keep this away (somebody else decides that)."""
    mine = Attempt(
        session,
        kind,
        uuid.uuid4().hex,
        now_ms(),
        first,
        account=account,
        process=process,
        terminal=terminal,
    )
    if _path(session) is None:
        return True, mine
    try:
        with _locked(session):
            held = read(session)
            if held is not None and held.open and not again:
                now = _settled(held, proof)
                if not now:
                    return False, held
            _write(mine)
            _sweep(session)
    except _Busy:
        return again, mine if again else _unreadable(session, "another start is asked for now")
    except OSError:
        return True, mine  # the disk never stops a start
    return True, mine


def in_the_way(
    session: str, kind: str = "", proof: Callable[[Attempt], bool] = happened
) -> Attempt | None:
    """The open attempt that keeps others of *session* away, settled first when it can be."""
    held = read(session)
    if held is None or not held.open or (kind and held.kind not in (kind, "")):
        return None
    now = _settled(held, proof)
    if not now:
        return held
    step(held, now, "seen by who came next")
    return None


def step(  # pylint: disable=too-many-arguments
    attempt: Attempt,
    new: str,
    detail: str = "",
    *,
    process: str = "",
    terminal: str = "",
) -> bool:
    """Write the next step of *attempt*, if it is still the one on file and open. Only a
    claim that is given back makes ``done`` to ``refused``."""
    if _path(attempt.session) is None:
        return False
    try:
        with _locked(attempt.session):
            held = read(attempt.session)
            if held is None or held.request != attempt.request or not held.kind:
                return False
            if not held.open and (held.step, new) != (DONE, REFUSED):
                return False
            _write(
                replace(
                    held,
                    step=new,
                    at=now_ms(),
                    detail=detail or held.detail,
                    process=process or held.process,
                    terminal=terminal or held.terminal,
                )
            )
    except (_Busy, OSError):
        return False
    return True


def job_settled(
    session: str, new: str, detail: str = "", *, process: str = "", given_back: bool = False
) -> None:
    """The start of the job itself settles the attempt that asked for its tab; *given_back*:
    it takes its own claim back, so what it had settled as ``done`` is refused."""
    held = read(session)
    if held is not None and held.kind == OPEN and (held.open or given_back):
        step(held, new, detail, process=process)


def text(attempt: Attempt) -> str:
    """What is known of an open attempt, in words for a person."""
    if not attempt.kind:
        return attempt.detail
    what = {
        OPEN: "a tab was asked for",
        RESUME: "a tab was asked for to resume it",
        CHANGE: "it is being moved to another account",
        RELAY: "a new session was asked for",
    }[attempt.kind]
    when = time.strftime("%H:%M:%S", time.localtime(attempt.at / 1000))
    return f"{what} at {when} and it is not known what became of it"
