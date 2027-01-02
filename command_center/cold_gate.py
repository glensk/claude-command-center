#!/usr/bin/env python3
"""May automation start this session now? One question to an external gate script.

A COLD session (its last answer is older than the prompt cache) re-reads its whole context
at full price on the next prompt, so only its user starts it, never automation. ccc does not
decide that itself: it runs ``<script> -q <session id> [-c <config dir>]`` and reads the
exit code:

* ``0`` — the session may be started;
* ``3`` — it is cold (for a closed session: its last answer is too old);
* ``4`` — no network, or the machine is only half awake: ask again on the next pass.

Any other code, a timeout and a missing script mean the question has no answer. Every
sender then HOLDS its event: nothing is typed or launched, nothing is lost.

The script is ``cold_gate_script`` in config.toml; ``""`` means ``hooks/cold-gate.py`` in
the Claude home. A ``.py`` script runs under ccc's own interpreter.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from . import config
from .models import short_id

TIMEOUT_SEC = 5.0

START = "start"
COLD = "cold"
OFFLINE = "offline"
NO_ANSWER = "no_gate"

_BY_EXIT = {0: START, 3: COLD, 4: OFFLINE}


class Answer(NamedTuple):
    """``code`` is one of the constants above, ``why`` names the fault of ``no_gate``."""

    code: str
    why: str = ""

    @property
    def start(self) -> bool:
        """True only when the gate said so."""
        return self.code == START

    @property
    def notable(self) -> bool:
        """The hold needs the user (``offline`` ends by itself on a later pass)."""
        return self.code in (COLD, NO_ANSWER)


def script_path() -> Path:
    """The configured gate script, else the default one in the Claude home."""
    configured = config.load_config().cold_gate_script.strip()
    if configured:
        return Path(configured).expanduser()
    return config.claude_home() / "hooks" / "cold-gate.py"


def ask(session_id: str, config_dir: str = "", *, timeout: float = TIMEOUT_SEC) -> Answer:
    """Ask the gate about *session_id*; *config_dir* is the account it would run on (``""``
    = unknown, the script finds it). Never raises."""
    script = script_path()
    if not script.is_file():
        return Answer(NO_ANSWER, "script not found")
    argv = [sys.executable] if script.suffix == ".py" else []
    argv += [str(script), "-q", session_id]
    if config_dir:
        argv += ["-c", config_dir]
    try:
        # No pipes: a grandchild that outlives a killed script must not keep us waiting.
        code = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        ).returncode
    except subprocess.TimeoutExpired:
        return Answer(NO_ANSWER, f"no answer within {timeout:g} s")
    except OSError as exc:
        return Answer(NO_ANSWER, f"cannot run the script ({type(exc).__name__})")
    known = _BY_EXIT.get(code)
    return Answer(known) if known else Answer(NO_ANSWER, f"the script failed (exit {code})")


def held_text(answer: Answer, session_id: str) -> str:
    """Why a delivery to *session_id* is held and what ends the hold."""
    short = short_id(session_id).strip()
    if answer.code == COLD:
        line = config.load_config().cold_gate_start_line.strip() or "ccc resume {session}"
        return (
            f"session {short} is cold and only you start it: type in its tab, or run "
            f"`{line.replace('{session}', session_id)}`"
        )
    if answer.code == OFFLINE:
        return f"no network for session {short}; the next pass tries again"
    return (
        f"cannot tell whether session {short} is cold: {answer.why} "
        "(set `cold_gate_script` in config.toml)"
    )
