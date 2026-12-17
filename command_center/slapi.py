#!/usr/bin/env python3
"""In-process status-line API: ``ccc aim --format bar``, ``ccc statusline`` and the glyph.

A long-running caller (a per-user status-line daemon) serves the status lines of many
Claude Code tabs, of different accounts, from one interpreter. It cannot set ``os.environ``
around a call, so everything the ``ccc`` command line reads from its environment is passed
explicitly here: the account (``CLAUDE_CONFIG_DIR``), the Claude home, ccc's app home, the
role-mark dir (one :class:`Caller`), the status-line payload and the clock.

Each function returns what the matching command prints and does the same writes, through
the same code (:func:`command_center.entrypoint.aim_output` and
:class:`command_center.entrypoint.StatuslinePlan`, the ``ccc`` fast path):

* :func:`aim_text` — ``ccc aim --session <sid> --format <fmt>``; read-only.
* :func:`statusline` — ``ccc statusline --session <sid> [--capture-usage]`` with the payload
  on stdin: the rows plus the seat row, after the side effects (usage-cache write, seat-full
  file, effort, role mark, shared-store beat).
* :func:`run_effects` — those side effects alone (no store read, no text).
* :func:`display` — the rows and the seat row alone, writing nothing.
* :func:`print_glyph` — ``ccc statusline --print-glyph``.
* :func:`change_stamp_dir`, :func:`change_stamp_scopes`, :func:`change_stamps` — when to
  recompute: the change stamps (:mod:`command_center.changestamp`) a publication bumps.

Where the command line answers through the full CLI (an old or missing ``state.db``, a
session live under two accounts, an unreadable config.toml) these raise :class:`Unsupported`
before any write: the caller falls back to running ``ccc`` for that tab. A payload carrying
an effort level is served here, its write going through :func:`capture_effort` (``Store``,
as the CLI does).

The clock is the sample's own time. An out-of-order sample (older than what an earlier call
stored) never moves a stored clock backwards: the usage merge runs at the stored
``captured_at``, the seat-full stamp at the stored ``at``, the beat's guard only ever moves
forward and an older effort sample for the same session is dropped.

The command line is untouched: ``ccc`` keeps its own fast path and ``CCC_NO_FASTPATH``.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=duplicate-code  # entrypoint's read-only SQLite reads share these idioms
import os
import sqlite3
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .entrypoint import (
    AIM_FORMATS,
    Caller,
    StatuslinePlan,
    _sqlite_uri,
    _Unsupported,
    aim_output,
)

#: Raised (before any write) when the command line must answer instead.
Unsupported = _Unsupported

#: The environment variables a :class:`Caller` carries, by field.
CALLER_VARS = {
    "config_dir": "CLAUDE_CONFIG_DIR",
    "claude_home": "CLAUDE_HOME",
    "ccc_home": "CCC_HOME",
    "role_mark_dir": "CCC_ROLE_MARK_DIR",
}

#: Effort clocks kept per ``(app home, session id)``; cleared when it grows past this.
_EFFORT_CLOCK_MAX = 4096
_EFFORT_CLOCK: dict[tuple[str, str], int] = {}
_EFFORT_LOCK = threading.Lock()


def make_caller(
    config_dir: str = "",
    claude_home: str = "",
    ccc_home: str = "",
    role_mark_dir: str = "",
) -> Caller:
    """A validated :class:`Caller`: each value ``""`` (unset) or an absolute path.

    ``ValueError`` names the first field that is neither.
    """
    values = {
        "config_dir": config_dir,
        "claude_home": claude_home,
        "ccc_home": ccc_home,
        "role_mark_dir": role_mark_dir,
    }
    for field, value in values.items():
        if not isinstance(value, str) or (value and not os.path.isabs(value)):
            raise ValueError(f"{CALLER_VARS[field]} must be unset or an absolute path")
    return Caller(**values)


def caller_from_env(env: Mapping[str, str]) -> Caller:
    """The :class:`Caller` of a process whose environment is *env* (missing = unset)."""
    return make_caller(**{field: env.get(var, "") for field, var in CALLER_VARS.items()})


def aim_text(caller: Caller, session_id: str, fmt: str = "bar") -> str:
    """``ccc aim --session <session_id> --format <fmt>`` stdout; read-only."""
    if fmt not in AIM_FORMATS:
        raise ValueError(f"aim format must be one of {', '.join(AIM_FORMATS)}")
    if not session_id:
        raise Unsupported("session by cwd needs the live registry")
    return aim_output(fmt, session_id, caller.app_home())


def _plan(
    caller: Caller,
    session_id: str | None,
    payload: dict | None,
    now: int,
    *,
    capture: bool,
    render: bool,
) -> StatuslinePlan:
    """:class:`StatuslinePlan` for *caller*; any read error is :class:`Unsupported`."""

    def effort(data: dict) -> object:
        return capture_effort(caller, data, now)

    try:
        return StatuslinePlan(
            session_id or None,
            capture,
            payload,
            now,
            caller=caller,
            effort=effort,
            render=render,
        )
    except _Unsupported:
        raise
    except Exception as exc:  # pylint: disable=broad-exception-caught  # the CLI answers
        raise Unsupported(repr(exc)) from exc


def statusline(
    caller: Caller,
    payload: dict | None,
    now: int,
    *,
    session_id: str | None = None,
    capture: bool = True,
) -> str:
    """``ccc statusline [--session <session_id>] [--capture-usage]`` stdout, with its writes.

    *payload* is the parsed status-line JSON (``None``: none or unparsable). As on the
    command line it is read only with *capture* or without a *session_id* (which it then
    supplies). The text is rendered first, then the writes run, then the seat row is
    judged; ``""`` when no session id is known (the usage write still runs).
    """
    if session_id and not capture:
        payload = None
    plan = _plan(caller, session_id, payload, now, capture=capture, render=True)
    row = plan.row(plan.effects())
    return plan.text + row if plan.text else ""


def run_effects(
    caller: Caller, payload: dict | None, now: int, *, session_id: str | None = None
) -> dict[str, Any] | None:
    """The side effects of a ``--capture-usage`` render alone; the judged seat-full document.

    Usage-cache write, seat-full refresh, effort, role mark and beat, in the command line's
    order, without reading the session's store row or rendering text.
    """
    plan = _plan(caller, session_id, payload, now, capture=True, render=False)
    return plan.effects()


def display(caller: Caller, session_id: str, now: int) -> str:
    """``ccc statusline --session <session_id>`` stdout without any write.

    The seat row is judged from the usage cache at *now*, as a render without
    ``--capture-usage`` does.
    """
    plan = _plan(caller, session_id, None, now, capture=False, render=True)
    return plan.text + plan.row(None) if plan.text else ""


def _stored_effort(db: str, session_id: str) -> str | None:
    """The stored ``effort`` of *session_id* over a read-only connection (``None``: unknown)."""
    try:
        con = sqlite3.connect(_sqlite_uri(db), uri=True)
    except sqlite3.Error:
        return None
    try:
        row = con.execute(
            "SELECT effort FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return None if row is None else str(row[0] or "")


def capture_effort(caller: Caller, payload: dict, now: int) -> bool:
    """The CLI's effort capture for *caller*'s store; ``True`` when a level was written.

    The payload's effort level (``slrender.effort_from_payload``) is written to its session
    through ``Store`` only when it differs from the stored one (a read-only compare first).
    A sample older than the last one seen for the same session is dropped. Never raises.
    """
    from . import slrender

    try:
        level = slrender.effort_from_payload(payload)
        sid = payload.get("session_id") or payload.get("sessionId")
        if not level or not isinstance(sid, str) or not sid:
            return False
        app_home = caller.app_home()
        with _EFFORT_LOCK:
            key = (app_home, sid)
            if now < _EFFORT_CLOCK.get(key, now):
                return False
            if len(_EFFORT_CLOCK) >= _EFFORT_CLOCK_MAX:
                _EFFORT_CLOCK.clear()
            _EFFORT_CLOCK[key] = now
        db = os.path.join(app_home, "state.db")
        if _stored_effort(db, sid) == level:
            return False
        from .store import Store  # pylint: disable=import-outside-toplevel  # heavy, rare

        with Store(Path(db)) as store:
            session = store.get(sid)
            if session is None or (session.effort or "") == level:
                return False
            store.update_fields(sid, effort=level)
            return True
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # never breaks
        return False


#: The scope names of the change stamp (:mod:`command_center.changestamp`).
CHANGE_STAMP_ALL = "all"
CHANGE_STAMP_SID_PREFIX = "sid-"
CHANGE_STAMP_SEAT_PREFIX = "seat-"


def change_stamp_dir(caller: Caller) -> Path:
    """The change-stamp directory of *caller*'s app home (it may not exist yet).

    Every publication that changes what :func:`statusline` / :func:`display` /
    :func:`aim_text` return for some tab replaces one file in it (``sid-<session id>``,
    ``seat-<account label>`` or ``all``; :mod:`command_center.changestamp`). A caller
    watching it recomputes only the tabs of the bumped scopes; without it, keep a TTL.
    """
    from . import changestamp

    return changestamp.stamp_dir(caller.app_home())


def change_stamp_scopes(caller: Caller, session_id: str) -> tuple[str, ...]:
    """The scopes whose bump changes *session_id*'s text under *caller*.

    ``all``, ``sid-<session_id>`` and ``seat-<own account>`` (the seat scope only when the
    caller's account is a configured one and config.toml is readable). Never raises.
    """
    from . import changestamp, usagecache
    from .entrypoint import statusline_config

    scopes = [changestamp.SCOPE_ALL]
    sid = changestamp.sid_scope(session_id)
    if sid is not None:
        scopes.append(sid)
    try:
        cfg = statusline_config(caller.app_home())
        dirs = usagecache.parse_claude_accounts(cfg["claude_accounts"], caller.default_home())
        own = usagecache.account_from_env(dirs, caller.config_dir)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # never raises
        own = None
    seat = changestamp.seat_scope(own)
    if seat is not None:
        scopes.append(seat)
    return tuple(scopes)


def change_stamps(caller: Caller) -> dict[str, tuple[int, int]]:
    """``{scope: (counter, publication ns)}`` of *caller*'s stamps (``{}``: none yet)."""
    from . import changestamp

    return changestamp.read(change_stamp_dir(caller))


def _config_lists(app_home: str) -> tuple[list[str], list[str]]:
    """``(claude_accounts, claude_account_emails)`` as ``load_config`` reads them.

    A missing or unreadable config.toml is the defaults (empty), as ``load_config`` has it.
    """
    import tomllib

    try:
        with open(os.path.join(app_home, "config.toml"), "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    accounts = data.get("claude_accounts", [])
    emails = data.get("claude_account_emails", [])
    return (
        accounts if isinstance(accounts, list) else [],
        emails if isinstance(emails, list) else [],
    )


def print_glyph(caller: Caller) -> str:
    """``ccc statusline --print-glyph`` stdout: the caller's account badge, or ``""``.

    The identity hard link (``claude_account_emails``) is re-read from the account's
    ``.claude.json`` on every call, so a re-login to another account in the same config dir
    (identity drift) shows on the next call.
    """
    from . import accounts, config, usagecache

    entries, email_entries = _config_lists(caller.app_home())
    default_home = caller.default_home() or usagecache.claude_home()
    try:
        default_dir = default_home.expanduser().resolve()
    except OSError:
        default_dir = default_home.expanduser()
    dirs = usagecache.parse_claude_accounts(entries, default_home)
    emails = config.parse_claude_account_emails(email_entries)
    config_dir = Caller._var(caller.config_dir, "CLAUDE_CONFIG_DIR")  # pylint: disable=protected-access
    return accounts.account_glyph(
        config_dir, dirs, emails, default_dir=default_dir, home=Path.home()
    )


__all__ = [
    "CALLER_VARS",
    "CHANGE_STAMP_ALL",
    "CHANGE_STAMP_SEAT_PREFIX",
    "CHANGE_STAMP_SID_PREFIX",
    "Caller",
    "Unsupported",
    "aim_text",
    "caller_from_env",
    "capture_effort",
    "change_stamp_dir",
    "change_stamp_scopes",
    "change_stamps",
    "display",
    "make_caller",
    "print_glyph",
    "run_effects",
    "statusline",
]
