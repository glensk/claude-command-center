#!/usr/bin/env python3
"""The ``ccc`` dispatcher: fast paths for ``aim``, ``statusline`` and bridge reads, else ``cli``.

``ccc aim`` and ``ccc statusline --session <sid> --capture-usage`` run on every status-line
render of every live session. Importing :mod:`command_center.cli` (models, config, store,
adapters, ~33 dataclass bodies, argparse) was most of each process, so this module — the
target of the ``ccc`` console script and of ``python -m command_center`` — answers both
itself from a read-only SQLite connection (no schema DDL, no commit, only the columns it
prints), a light read of the config keys it needs and the shared stdlib modules
(:mod:`.bars`, :mod:`.slrender`, :mod:`.rolemark`, :mod:`.livestatus`, :mod:`.usagecache`,
:mod:`.staffrole`, :mod:`.seatfull`) that ``cli`` runs too. It hands the untouched argv to
:func:`command_center.cli.main` instead, before writing anything, whenever it cannot
answer exactly as ``cli`` would. ``CCC_NO_FASTPATH=1`` sends every verb to ``cli`` (the
kill switch and rollback lever).

``aim`` falls through when:

* no session id is given and none is in the environment (the live-registry lookup by
  cwd needs the adapter);
* the DB file is missing (``cli`` creates it), or any SQLite error — a missing column or
  table of an older DB (``cli`` migrates it), a corrupt file (``cli`` raises the error);
* argv is anything but the exact forms :func:`parse_aim_argv` reads by hand
  (``--session X``, ``--session=X``, ``--format F``, ``--format=F``, F a valid format):
  ``-h``, abbreviations, unknown options, invalid formats and missing values all go to
  ``cli``'s argparse parser (built by :func:`add_aim_parser`), so help, errors and exit
  codes are argparse's own bytes. Importing argparse on Python 3.14 alone costs ~100 M
  instructions (``_colorize`` → dataclasses, inspect, ast), a third of a served ``aim``.

``statusline`` (:func:`statusline_output`) falls through when:

1. argv is anything but ``--session X``, ``--session=X`` and ``--capture-usage``
   (:func:`parse_statusline_argv`): ``-h``, abbreviations, ``--print-glyph``, unknown
   options;
2. the DB file is missing, or any SQLite error;
3. the stdin payload carries a valid effort level (its write goes through ``Store``);
4. any session id is LIVE under two accounts (``cli`` warns on stderr for each);
5. config.toml exists but cannot be read or parsed;
6. any other exception while reading or rendering (``cli`` reproduces its own error).

stdin (read once, when ``--capture-usage`` is given or no ``--session``) is put back as an
:class:`io.StringIO` before any fall-through, so ``cli`` reads the same text. Everything is
read and rendered first; only then come the usage-cache write, the seat-full file and the
seat row judged after it (tp#2877 B7, as ``cli`` orders them), the role-mark sync, the
shared-store beat and the single stdout write. No session id at all: the usage write only,
no output.

Before all of that, a call on the list ``pass_on_list`` goes to another program
(:mod:`command_center.passon`; no list, no change).

:data:`BRIDGE_COMMANDS` with ``-j`` run ``cli``'s own handlers from a parser of the bridge
commands only. They fall through without ``-j`` and on help, an abbreviated option or any
argv error, before stdin is read (:func:`command_center.bridge_cli.parse_direct`).

The statusline is a named ``last_beat`` source (tp#2372 Design 7, :func:`_statusline_beat`):
with ``shared_store_path`` unset it touches no shared file and imports nothing more. On, it
reads the session's stored beat without a lock and writes nothing while that beat is
younger than 60 s, the hook beat's throttle; a stale beat is one guarded update (the guards
of :mod:`.shared_store`, restated stdlib-only) with a 0 s busy timeout, skipped when another
connection holds the write lock. A shared file with the owner's views gets no beat at all.
A beat never changes the output or the exit status.

Each output is computed whole (:func:`command_center.bars.aim_line`,
:func:`command_center.slrender.statusline_text`, shared with ``cli``) before the single
write, inside the same broken-pipe guard every console script uses.

:mod:`command_center.slapi` serves the same answers in-process (a status-line daemon): it
passes a :class:`Caller` (account, homes, role-mark dir) and the clock explicitly to
:func:`aim_output` and :class:`StatuslinePlan`; the command line passes neither and reads
its own environment, as before.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=too-many-lines  # one module serves every fast path, nothing else is loaded
import io
import os
import sqlite3
import sys
from typing import TYPE_CHECKING, Any

from . import __version__, brokenpipe, callcount

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable
    from pathlib import Path

DESCRIPTION = "Command center for parked Claude Code sessions (AIM, progress, next-step)."

AIM_FORMATS = ("statusline", "plain", "bar")
AIM_DEFAULT_FORMAT = "statusline"


def hot_root_parser() -> argparse.ArgumentParser:
    """The root parser of a single-subcommand (hot) ``ccc`` run; see ``cli.build_parser``."""
    import argparse  # pylint: disable=import-outside-toplevel,redefined-outer-name

    root = argparse.ArgumentParser(
        prog="ccc",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=DESCRIPTION,
    )
    root.add_argument("--version", action="version", version=f"ccc {__version__}")
    return root


def add_aim_parser(sub: Any) -> argparse.ArgumentParser:
    """`ccc aim` — the status line's progress-bar lookup, once per render."""
    p_aim: argparse.ArgumentParser = sub.add_parser(
        "aim", help="status-line lookup of a session's done-condition"
    )
    p_aim.add_argument("--session")
    p_aim.add_argument("--format", choices=list(AIM_FORMATS), default=AIM_DEFAULT_FORMAT)
    return p_aim


class _Unsupported(Exception):
    """The fast path cannot answer exactly like ``cli``; nothing was written yet."""


def parse_aim_argv(argv: list[str]) -> tuple[str | None, str]:
    """``(session, format)`` from ``aim``'s options, or :class:`_Unsupported`.

    Reads only what :func:`add_aim_parser` would parse to the same values: exact long
    options, ``=`` or separate-token values (a separate value never starts with ``-``,
    where argparse may read it as an option), a valid format, last occurrence wins.
    Everything else is argparse's to answer.
    """
    session: str | None = None
    fmt = AIM_DEFAULT_FORMAT
    i = 0
    while i < len(argv):
        token = argv[i]
        name, sep, value = token.partition("=")
        if name not in ("--session", "--format"):
            raise _Unsupported(token)
        if not sep:
            if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
                raise _Unsupported(token)
            i += 1
            value = argv[i]
        if name == "--session":
            session = value
        elif value in AIM_FORMATS:
            fmt = value
        else:
            raise _Unsupported(token)
        i += 1
    return session, fmt


class Caller:
    """The environment of the process a status-line answer is for (``slapi``'s context).

    Each field is that process's variable: ``None`` reads this process's own environment
    (the ``ccc`` command line), ``""`` is the variable unset, anything else its value. The
    in-process API (:mod:`command_center.slapi`) passes every field, so one interpreter can
    serve tabs of different accounts interleaved without ever touching ``os.environ``. A
    plain slotted class: no ``dataclasses``/``namedtuple`` cost on the ``ccc aim`` path.
    """

    __slots__ = ("ccc_home", "claude_home", "config_dir", "role_mark_dir")

    def __init__(
        self,
        config_dir: str | None = None,
        claude_home: str | None = None,
        ccc_home: str | None = None,
        role_mark_dir: str | None = None,
    ) -> None:
        self.config_dir = config_dir  # CLAUDE_CONFIG_DIR ("" = the default account)
        self.claude_home = claude_home  # CLAUDE_HOME
        self.ccc_home = ccc_home  # CCC_HOME
        self.role_mark_dir = role_mark_dir  # CCC_ROLE_MARK_DIR

    def __repr__(self) -> str:
        fields = ", ".join(f"{name}={getattr(self, name)!r}" for name in self.__slots__)
        return f"Caller({fields})"

    @staticmethod
    def _var(value: str | None, name: str) -> str:
        return os.environ.get(name, "") if value is None else value

    def app_home(self) -> str:
        """``config.app_home()`` without importing config: ``$CCC_HOME`` > ``$CLAUDE_HOME``."""
        home = self._var(self.ccc_home, "CCC_HOME") or self._var(self.claude_home, "CLAUDE_HOME")
        if not home:
            home = os.path.join(os.path.expanduser("~"), ".claude")
        return os.path.join(home, "command-center")

    def default_home(self) -> Path | None:
        """The default account's dir (``usagecache.claude_home``); ``None`` = this process's."""
        from pathlib import Path  # pylint: disable=redefined-outer-name

        if self.claude_home is None:
            return None
        return Path(self.claude_home) if self.claude_home else Path.home() / ".claude"

    def mark_dir(self) -> Path | None:
        """``rolemark.role_mark_dir`` for this caller; ``None`` = this process's."""
        from pathlib import Path  # pylint: disable=redefined-outer-name

        if self.role_mark_dir is None:
            return None
        if self.role_mark_dir:
            return Path(self.role_mark_dir)
        return Path.home() / ".cache" / "ccc-role-mark"


#: The ``ccc`` command line: every variable from this process's environment.
ENV_CALLER = Caller()


def _app_home() -> str:
    """``config.app_home()`` without importing config: ``$CCC_HOME`` > ``$CLAUDE_HOME``."""
    return ENV_CALLER.app_home()


def _sqlite_uri(path: str) -> str:
    """A read-only ``file:`` URI for *path* (``%``, ``?`` and ``#`` escaped)."""
    quoted = path.replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    return f"file:{quoted}?mode=ro"


def aim_on_main_line(app_home: str) -> bool:
    """``load_config().aim_on_main_line`` from config.toml alone (unreadable → default)."""
    import tomllib

    try:
        with open(os.path.join(app_home, "config.toml"), "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return False  # missing → DEFAULTS; load_config falls back to DEFAULTS when unreadable
    return bool(data.get("aim_on_main_line", False))


def _read_session(db: str, session_id: str) -> tuple[Any, ...] | None:
    """``(aim, manual_progress, aim_met, deadline, blocked_on, checked, total)`` or None."""
    try:
        con = sqlite3.connect(_sqlite_uri(db), uri=True)
    except sqlite3.Error as exc:
        raise _Unsupported from exc
    try:
        row = con.execute(
            "SELECT aim, manual_progress, aim_met, deadline, blocked_on "
            "FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None or not row[0]:
            return None
        done, total = con.execute(
            "SELECT COALESCE(SUM(checked), 0), COUNT(*) FROM subgoals WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise _Unsupported from exc
    finally:
        con.close()
    return (*row, int(done), int(total))


def aim_output(fmt: str, session_id: str, app_home: str | None = None) -> str:
    """The complete stdout of ``ccc aim`` for *session_id*, or :class:`_Unsupported`.

    *app_home* is ccc's state dir (``None``: this process's, :func:`_app_home`).
    """
    from .bars import aim_line, effective_progress

    app_home = app_home or _app_home()
    db = os.path.join(app_home, "state.db")
    if not os.path.isfile(db):
        raise _Unsupported("no DB yet")
    found = _read_session(db, session_id)
    if found is None:
        return aim_line(fmt, None)
    aim, manual, aim_met, deadline, blocked_on, checked, total = found
    if fmt == "plain":
        return aim_line(fmt, aim)
    return aim_line(
        fmt,
        aim,
        fraction=effective_progress(manual, checked, total),
        aim_met=bool(aim_met),
        deadline=deadline,
        blocked_on=blocked_on,
        main_line=fmt == "bar" and aim_on_main_line(app_home),
    )


def _serve_aim(argv: list[str]) -> int:
    """Parse and answer ``ccc aim``; raises :class:`_Unsupported` before any output."""
    session, fmt = parse_aim_argv(argv[1:])
    session_id = (
        session or os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    )
    if not session_id:
        raise _Unsupported("session by cwd needs the live registry")
    text = aim_output(fmt, session_id)
    if text:
        sys.stdout.write(text)
    return 0


# ---- ccc statusline ----------------------------------------------------------------------


def parse_statusline_argv(argv: list[str]) -> tuple[str | None, bool]:
    """``(session, capture_usage)`` from ``statusline``'s options, or :class:`_Unsupported`.

    Reads only ``--session X`` / ``--session=X`` (a separate value never starts with ``-``;
    last one wins) and ``--capture-usage``, in any order. ``-h``, abbreviations,
    ``--print-glyph`` and anything else are argparse's to answer.
    """
    session: str | None = None
    capture = False
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--capture-usage":
            capture = True
            i += 1
            continue
        name, sep, value = token.partition("=")
        if name != "--session":
            raise _Unsupported(token)
        if not sep:
            if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
                raise _Unsupported(token)
            i += 1
            value = argv[i]
        session = value
        i += 1
    return session, capture


#: The config keys the status line reads, with their ``config.DEFAULTS`` values (a test
#: pins the equality). Values are taken raw from config.toml, as ``Config(**data)`` does.
STATUSLINE_CONFIG_DEFAULTS: dict[str, Any] = {
    "aim_score": True,
    "aim_history": True,
    "aim_score_threshold": 50,
    "claude_accounts": [],
    "shared_store_path": "",
    "relay_switch_weekly_pct": 98,
    "relay_switch_windows": ["seven_day"],
}
#: :mod:`.shared_store`'s beat throttle and guard names without importing it (it loads
#: ``config``); ``tests/test_statusline_beat.py`` pins each equality.
BEAT_INTERVAL_MS = 60_000
SHARED_COMPONENT_KEY = "ccc_shared_schema"
SHARED_COMPONENT_VERSION = "1"
SHARED_BACKEND_KEY = "backend"
SHARED_MAINTENANCE = "maintenance"
SHARED_EPOCH_KEY = "holder_authority_epoch"
SHARED_PINS_TABLE = "shared_store_pins"
#: From this ``user_version`` on only the owner's program writes the file, and nobody beats.
SHARED_VIEWS_VERSION = 1000


class SessionView:  # pylint: disable=too-many-instance-attributes,too-few-public-methods  # a row
    """The :class:`~command_center.models.Session` attributes the status line reads.

    Class attributes are ``Session``'s defaults (a test pins the equality); an instance
    carries one ``sessions`` row read with :data:`STATUSLINE_COLUMNS`.
    """

    aim: str | None = None
    short_aim: str | None = None
    aim_score: int = -1
    aim_prev: str | None = None
    aim_met: bool = False
    manual_progress: int | None = None
    next_step: str | None = None
    drift_severity: str = ""
    drift_reason: str | None = None
    drift_ack_at: int = 0
    fire_at: int = 0
    todos: str | None = None
    status: str = "idle"
    done: bool = False
    handed_off_to: str | None = None
    first_aim: str | None = None
    first_short_aim: str | None = None

    def __init__(self, values: dict[str, Any]) -> None:
        for name, value in values.items():
            setattr(self, name, value)


#: The ``sessions`` columns of :class:`SessionView`, in SELECT order (``first_aim`` /
#: ``first_short_aim`` follow from :data:`slrender.FIRST_AIM_SELECT`).
STATUSLINE_COLUMNS: tuple[str, ...] = (
    "aim",
    "short_aim",
    "aim_score",
    "aim_prev",
    "aim_met",
    "manual_progress",
    "next_step",
    "drift_severity",
    "drift_reason",
    "drift_ack_at",
    "fire_at",
    "todos",
    "status",
    "done",
    "handed_off_to",
)
#: Columns ``store._BOOL_COLUMNS`` coerces with ``bool()``.
_VIEW_BOOL_COLUMNS = frozenset({"aim_met", "done"})


def statusline_config(app_home: str) -> dict[str, Any]:
    """:data:`STATUSLINE_CONFIG_DEFAULTS` layered with config.toml, or :class:`_Unsupported`.

    A missing file is the defaults (``load_config`` does the same); an existing file that
    cannot be read or parsed falls through (``load_config`` would silently use defaults).
    """
    import tomllib

    data = {
        key: list(value) if isinstance(value, list) else value
        for key, value in STATUSLINE_CONFIG_DEFAULTS.items()
    }
    path = os.path.join(app_home, "config.toml")
    if not os.path.exists(path):
        return data
    try:
        with open(path, "rb") as handle:
            loaded = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise _Unsupported("unreadable config.toml") from exc
    for key in STATUSLINE_CONFIG_DEFAULTS:
        if key in loaded:
            data[key] = loaded[key]
    return data


def _read_statusline_row(
    db: str, session_id: str
) -> tuple[SessionView, int, int, int, tuple[int, int] | None] | None:
    """``(view, checked, total, aim_index, armed)`` of *session_id*, ``None`` for no row.

    The reads of ``Store.get`` / ``progress`` / ``count_aim_history`` /
    ``armed_draft_summary`` over a read-only connection; any SQLite error (a missing column
    or table, a corrupt file) is :class:`_Unsupported`.
    """
    from .slrender import FIRST_AIM_SELECT

    columns = ", ".join(f"s.{name}" for name in STATUSLINE_COLUMNS)
    try:
        con = sqlite3.connect(_sqlite_uri(db), uri=True)
    except sqlite3.Error as exc:
        raise _Unsupported from exc
    try:
        row = con.execute(
            f"SELECT {columns}, {FIRST_AIM_SELECT} FROM sessions s WHERE s.session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        names = (*STATUSLINE_COLUMNS, "first_aim", "first_short_aim")
        values = {
            name: bool(value) if name in _VIEW_BOOL_COLUMNS else value
            for name, value in zip(names, row, strict=True)
        }
        view = SessionView(values)
        checked, total = con.execute(
            "SELECT COALESCE(SUM(checked), 0), COUNT(*) FROM subgoals WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        (history,) = con.execute(
            "SELECT COUNT(*) FROM aim_history WHERE session_id = ?", (session_id,)
        ).fetchone()
        earliest, count = con.execute(
            "SELECT MIN(fire_at), COUNT(*) FROM sessions WHERE archived = 0 AND fire_at > 0"
        ).fetchone()
    except sqlite3.Error as exc:
        raise _Unsupported from exc
    finally:
        con.close()
    aim_index = int(history) or (1 if view.aim else 0)
    armed = (int(earliest), int(count)) if count else None
    return view, int(checked), int(total), aim_index, armed


def _live_status_value(homes: list[Any], session_id: str, view: SessionView) -> str:
    """The status ``cli`` shows: the live-registry ladder when *session_id* runs, else stored.

    ``adapter.discover()`` + ``is_halted`` + ``models.derive_status`` over the shared
    :mod:`.livestatus` rules. An id LIVE under two accounts anywhere in the registry is
    :class:`_Unsupported` (``cli`` warns about it on stderr).
    """
    from . import livestatus

    status_value = view.status
    try:
        groups: dict[Any, list[dict[str, Any]]] = {}
        for home in homes:
            sessions_dir = home / "sessions"
            if not sessions_dir.is_dir():
                continue
            home_str = str(home)
            for path in sessions_dir.glob("*.json"):
                fields = livestatus.parse_registry_entry(path, home_str, livestatus.pid_alive)
                if fields is not None:
                    groups.setdefault(fields["session_id"], []).append(fields)
        chosen: dict[str, Any] | None = None
        for key, entries in groups.items():
            index, conflict = livestatus.resolve_registry_group(
                [(e["alive"], e["updated_at"], e["config_dir"]) for e in entries]
            )
            if conflict is not None:
                raise _Unsupported("session live under two accounts")
            if key == session_id:
                chosen = entries[index]
        if chosen is not None:
            halted = False
            if chosen["alive"]:
                transcript = livestatus.find_transcript(
                    [home / "projects" for home in homes], chosen["cwd"], session_id
                )
                halted = (
                    transcript is not None
                    and livestatus.halt_record(livestatus.tail_records(transcript)) is not None
                )
            status_value = livestatus.derive_status_value(
                (chosen["raw_status"], bool(chosen["alive"])),
                (bool(view.done), view.handed_off_to or ""),
                halted,
            )
    except OSError:
        pass  # cli: the stored status stands
    return status_value


def _statusline_rows(
    app_home: str,
    session_id: str,
    cfg: dict[str, Any],
    now: int,
    default_home: Path | None = None,
) -> str:
    """The complete ``ccc statusline`` text for *session_id*, or :class:`_Unsupported`."""
    from . import slrender, staffrole, usagecache

    db = os.path.join(app_home, "state.db")
    if not os.path.isfile(db):
        raise _Unsupported("no DB yet")
    role_marker = staffrole.role_marker(session_id)
    staff_name = (staffrole.session_tab_name(session_id) or "") if role_marker else ""
    found = _read_statusline_row(db, session_id)
    if found is None:
        return slrender.statusline_text(
            None,
            status_value="",
            checked=0,
            total=0,
            aim_index=0,
            armed=None,
            role_marker=role_marker,
            staff_name=staff_name,
            threshold=0,
            aim_score=True,
            aim_history=True,
            now=now,
        )
    view, checked, total, aim_index, armed = found
    homes: list[Path] = list(
        usagecache.parse_claude_accounts(cfg["claude_accounts"], default_home).values()
    )
    return slrender.statusline_text(
        view,
        status_value=_live_status_value(homes, session_id, view),
        checked=checked,
        total=total,
        aim_index=aim_index,
        armed=armed,
        role_marker=role_marker,
        staff_name=staff_name,
        threshold=cfg["aim_score_threshold"],
        aim_score=bool(cfg["aim_score"]),
        aim_history=bool(cfg["aim_history"]),
        now=now,
    )


def _read_stdin_preserved() -> str:
    """Read stdin once and put the text back as a StringIO, so ``cli`` can read it again.

    A read error (``OSError``/``ValueError``) leaves an empty StringIO: ``cli``'s own read
    would have found nothing usable either. Anything else leaves stdin alone and declines.
    """
    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):
        raw = ""
    except Exception as exc:  # pylint: disable=broad-exception-caught  # cli reproduces it
        raise _Unsupported("stdin") from exc
    sys.stdin = io.StringIO(raw)
    return raw


def _beat_path(cfg: dict[str, Any]) -> str:
    """``shared_store.configured_path`` from the light config: ``""`` when the store is off."""
    raw = cfg.get("shared_store_path")
    raw = raw.strip() if isinstance(raw, str) else ""
    return os.path.expanduser(raw) if raw else ""


def _pinned_epoch(app_home: str) -> str | None:
    """The authority epoch ccc pinned in ``state.db`` (``SharedStore.pinned_epoch``), read-only.

    ``None`` when nothing is pinned yet (or the table is missing): the statusline never
    pins, the guarded hook writes do (``SharedStore._tx``).
    """
    try:
        con = sqlite3.connect(_sqlite_uri(os.path.join(app_home, "state.db")), uri=True)
    except sqlite3.Error:
        return None
    try:
        row = con.execute(
            f"SELECT value FROM {SHARED_PINS_TABLE} WHERE key = 'epoch'"  # noqa: S608
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return None if row is None else str(row[0])


def _beat_timing_row(hold_ms: float, db: str) -> None:
    """``shared_store._timing_row`` for the statusline beat (verb ``beat_statusline``)."""
    raw = os.environ.get("TP_TIMING_LOG", "").strip()
    if not raw:
        return
    import json
    from datetime import UTC, datetime

    row = {
        "kind": "ccc_write",
        "verb": "beat_statusline",
        "hold_ms": round(hold_ms, 2),
        "db": db,
        "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
    }
    try:
        path = os.path.expanduser(raw)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def _beat_guard_ok(con: sqlite3.Connection, pinned: str) -> bool:
    """``SharedStore._guard`` inside the write transaction: component, maintenance, epoch."""
    meta = {
        str(key): None if value is None else str(value)
        for key, value in con.execute(
            "SELECT key, value FROM meta WHERE key IN (?, ?, ?)",
            (SHARED_COMPONENT_KEY, SHARED_BACKEND_KEY, SHARED_EPOCH_KEY),
        )
    }
    return (
        meta.get(SHARED_COMPONENT_KEY) == SHARED_COMPONENT_VERSION
        and meta.get(SHARED_BACKEND_KEY) != SHARED_MAINTENANCE
        and meta.get(SHARED_EPOCH_KEY) == pinned
    )


def _file_id(path: str) -> tuple[int, int]:
    """Which file *path* names now (``shared_store.file_id``)."""
    found = os.stat(path)
    return (found.st_dev, found.st_ino)


def _takes_beats(con: sqlite3.Connection) -> bool:
    """False for a file with the owner's views; its connection then closes without a write."""
    if int(con.execute("PRAGMA user_version").fetchone()[0]) < SHARED_VIEWS_VERSION:
        return True
    if sys.version_info >= (3, 12):
        con.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    return False


def _beat_write(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    con: sqlite3.Connection, sid: str, now_ms: int, pinned: str, path: str, opened: tuple[int, int]
) -> float | None:
    """The guarded one-row beat update; the write-lock hold in ms, ``None`` if nothing written.

    Under the lock it asks again whether the file still takes beats and *path* still names
    the file that was *opened*: this process may have slept while another took its place.
    ``BEGIN IMMEDIATE`` with a 0 s busy timeout raises at once when another connection
    holds the write lock (the caller skips the beat).
    """
    import time

    con.execute("BEGIN IMMEDIATE")
    started = time.perf_counter()
    try:
        written = (
            _takes_beats(con)
            and _file_id(path) == opened
            and _beat_guard_ok(con, pinned)
            and con.execute(
                "UPDATE ccc_sessions SET last_beat = ? WHERE session_id = ? "
                "AND COALESCE(last_beat, 0) < ?",
                (now_ms, sid, now_ms - BEAT_INTERVAL_MS),
            ).rowcount
            > 0
        )
    except BaseException:
        con.execute("ROLLBACK")
        raise
    if not written:
        con.execute("ROLLBACK")
        return None
    con.execute("COMMIT")
    return (time.perf_counter() - started) * 1000


def _statusline_beat(app_home: str, shared_path: str, sid: str, now_ms: int | None = None) -> bool:
    """The statusline's throttled ``last_beat`` (tp#2372 Design 7); True if written.

    Stdlib only, like the rest of this module (a write run imports neither ``config``
    nor ``shared_store``). *now_ms* is the beat's clock (``None``: this instant); the
    guarded update never moves a stored beat backwards. The hook beat's contract
    (``SharedStore.beat``): the stored beat is read first without a lock and a beat younger
    than :data:`BEAT_INTERVAL_MS` writes nothing; a due beat is one ``BEGIN IMMEDIATE`` with
    a 0 s busy timeout (a held write lock skips it), the same guards as
    ``SharedStore._guard`` (component version, maintenance flag, the epoch ccc pinned;
    nothing pinned yet = skip) and one timing row.
    Never raises: a beat is advisory.
    """
    import time

    try:
        if not os.path.isfile(shared_path):
            return False
        now = int(time.time() * 1000) if now_ms is None else now_ms
        opened = _file_id(shared_path)
        con = sqlite3.connect(shared_path, timeout=0, isolation_level=None)
        try:
            con.execute("PRAGMA busy_timeout = 0")
            stored = "SELECT last_beat FROM ccc_sessions WHERE session_id = ?"
            row = con.execute(stored, (sid,)).fetchone() if _takes_beats(con) else None
            if row is None or int(row[0] or 0) >= now - BEAT_INTERVAL_MS:
                return False
            pinned = _pinned_epoch(app_home)
            if pinned is None:
                return False
            hold = _beat_write(con, sid, now, pinned, shared_path, opened)
        finally:
            con.close()
        if hold is None:
            return False
        _beat_timing_row(hold, shared_path)
        return True
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # advisory
        return False


def statusline_output(argv: list[str], now: int) -> tuple[str, Any]:
    """Read and render everything ``ccc statusline`` needs; ``(stdout text, writes)``.

    *argv* follows the verb; *now* is the clock every fire time is formatted against.
    *writes* is a no-argument callable doing the side effects (usage-cache write, the
    seat-full file, role-mark sync) — nothing is written before it runs — and returning the
    seat row (tp#2877 B7, judged after the usage write as ``cli`` does; ``""`` for none).
    :class:`_Unsupported` (stdin preserved) whenever ``cli`` must answer.
    """
    session, capture = parse_statusline_argv(argv)
    payload: dict | None = None
    if capture or not session:
        from . import usagecache

        payload = usagecache.loads_dict(_read_stdin_preserved())
    try:
        return _statusline_plan(session, capture, payload, now)
    except _Unsupported:
        raise
    except Exception as exc:  # pylint: disable=broad-exception-caught  # rule 6: cli answers
        raise _Unsupported(repr(exc)) from exc


def _statusline_plan(
    session: str | None, capture: bool, payload: dict | None, now: int
) -> tuple[str, Any]:
    """The read/render phase of :func:`statusline_output` (any exception → ``cli``)."""
    plan = StatuslinePlan(session, capture, payload, now)

    def writes() -> str:
        return plan.row(plan.effects())

    return plan.text, writes


class StatuslinePlan:  # pylint: disable=too-many-instance-attributes  # one field per write
    """One ``ccc statusline`` answer: the rendered text now, the side effects on demand.

    Construction reads and renders everything (any exception: the caller declines);
    :meth:`effects` then does the deferred writes in ``cli``'s order — usage cache, the
    seat-full file, effort (*effort* given), the role mark, the shared-store beat — and
    returns the judged seat-full document; :meth:`row` is the seat row after them.

    *caller* is the served process's environment (:class:`Caller`; ``None``: this
    process's, the command line). With an explicit caller *now* is also the clock of every
    write (the sample's own time, ``slapi``): the usage merge and the seat-full stamp never
    move backwards for an out-of-order sample and the beat is stamped *now*. *effort* is the
    write of a payload's effort level (``slapi``'s ``Store`` call); without one such a
    payload is :class:`_Unsupported` (``cli`` writes it). *render* ``False`` skips the store
    read (an effects-only run): :attr:`text` stays ``""``.
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        session: str | None,
        capture: bool,
        payload: dict | None,
        now: int,
        *,
        caller: Caller | None = None,
        effort: Callable[[dict], object] | None = None,
        render: bool = True,
    ) -> None:
        from . import slrender, usagecache

        sid = session
        if payload is not None:
            if effort is None and slrender.effort_from_payload(payload) is not None:
                raise _Unsupported("effort write goes through Store")
            if not sid:
                derived = payload.get("session_id") or payload.get("sessionId")
                if isinstance(derived, str) and derived:
                    sid = derived
        self.explicit = caller is not None
        self.caller = caller or ENV_CALLER
        self.app_home = self.caller.app_home()
        self.default_home = self.caller.default_home()
        self.now = now
        self.sid = sid
        self.payload = payload
        self.effort = effort if capture else None
        cfg: dict[str, Any] | None = None
        self.usage_write: tuple[dict, str, Path] | None = None
        self.seat_capture = capture and payload is not None
        if capture and payload is not None:
            cfg = statusline_config(self.app_home)
            dirs = usagecache.parse_claude_accounts(cfg["claude_accounts"], self.default_home)
            account = usagecache.account_from_env(dirs, self.caller.config_dir)
            rate_limits = payload.get("rate_limits")
            if account is not None and isinstance(rate_limits, dict):
                self.usage_write = (
                    rate_limits,
                    account,
                    usagecache.account_config_dir(account, dirs, self.default_home),
                )
        self.text = ""
        self.beat_path = ""
        if sid:
            cfg = cfg or statusline_config(self.app_home)
            if render:
                self.text = _statusline_rows(self.app_home, sid, cfg, now, self.default_home)
            self.beat_path = _beat_path(cfg)
        self.seat_cfg = (
            (cfg["relay_switch_weekly_pct"], cfg["relay_switch_windows"]) if cfg else (None, None)
        )
        self.seat_dirs = (
            usagecache.parse_claude_accounts(cfg["claude_accounts"], self.default_home)
            if cfg
            else {}
        )

    def _seat_now(self) -> int:
        """The seat-full clock: *now*, never older than the stored stamp (explicit caller)."""
        if not self.explicit:
            return self.now
        from pathlib import Path  # pylint: disable=redefined-outer-name

        from . import seatfull, usagecache

        stored = usagecache.loads_dict(_read_text(Path(self.app_home) / seatfull.FILE_NAME))
        stamped = stored.get("at") if stored else None
        if isinstance(stamped, int) and not isinstance(stamped, bool) and stamped > self.now:
            return stamped
        return self.now

    def effects(self) -> dict[str, Any] | None:
        """The deferred writes; the seat-full document judged by them (``None``: none)."""
        from pathlib import Path  # pylint: disable=redefined-outer-name

        from . import changestamp, rolemark, seatfull, usagecache

        if self.usage_write is not None:
            rate_limits, account, account_dir = self.usage_write
            try:
                if self.explicit:
                    usagecache.write_usage(
                        rate_limits,
                        account=account,
                        app_home=Path(self.app_home),
                        account_dir=account_dir,
                        now=self.now,
                        monotonic=True,
                    )
                else:
                    usagecache.write_usage(
                        rate_limits,
                        account=account,
                        app_home=Path(self.app_home),
                        account_dir=account_dir,
                    )
            except OSError:
                pass
        seat_doc = (
            seatfull.refresh(
                Path(self.app_home),
                self.seat_dirs,
                self.seat_cfg[0],
                self.seat_cfg[1],
                self._seat_now(),
            )
            if self.seat_capture
            else None
        )
        if self.effort is not None and self.payload is not None:
            self.effort(self.payload)
        if self.sid:
            rolemark.sync_role_mark(  # tp#1288
                self.sid,
                self.caller.mark_dir(),
                stamp_dir=Path(self.app_home) / changestamp.DIR_NAME,
            )
            if self.beat_path:  # tp#2372 Design 7
                now_ms = self.now * 1000 if self.explicit else None
                _statusline_beat(self.app_home, self.beat_path, self.sid, now_ms)
        return seat_doc

    def row(self, seat_doc: dict[str, Any] | None) -> str:
        """The seat row for the session's own account (``""`` without a session id)."""
        from pathlib import Path  # pylint: disable=redefined-outer-name

        from . import seatfull, usagecache

        if not self.sid:
            return ""
        own = usagecache.account_from_env(self.seat_dirs, self.caller.config_dir)
        return seatfull.statusline_row(
            Path(self.app_home), self.seat_dirs, self.seat_cfg, own, now=self.now, doc=seat_doc
        )


def _read_text(path: Path) -> str:
    """*path*'s text, ``""`` when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _serve_statusline(argv: list[str]) -> int:
    """Answer ``ccc statusline``; raises :class:`_Unsupported` before any write or output."""
    import time

    text, writes = statusline_output(argv[1:], int(time.time()))
    row = writes()
    if text:
        sys.stdout.write(text + row)
    return 0


#: ``-j`` commands answered without ``cli``: the ones other programs start all the time.
BRIDGE_COMMANDS = ("sessions", "inspect", "headless", "user-aims", "lineage")


def _serve_bridge(argv: list[str]) -> int:
    """Run a ``-j`` bridge command; raises :class:`_Unsupported` before it reads or prints."""
    from . import bridge_cli

    args = bridge_cli.parse_direct(hot_root_parser(), argv)
    if args is None:
        raise _Unsupported("the full parser answers")
    return int(args.func(args))


def _fastpath_disabled() -> bool:
    """``CCC_NO_FASTPATH=1``: every verb goes to ``cli`` (kill switch, rollback lever)."""
    return os.environ.get("CCC_NO_FASTPATH") == "1"


def _pass_on(args: list[str]) -> None:
    """Become the program of ``pass_on_program`` for a listed call (:mod:`.passon`), else return.

    Without the setting this costs one read of config.toml; no fault in here stops a call.
    """
    try:
        if os.environ.get("CCC_NO_FORWARD") == "1":
            return
        with open(os.path.join(_app_home(), "config.toml"), encoding="utf-8") as handle:
            text = handle.read()
        if "pass_on_list" in text:
            from . import passon

            passon.run(args, text)
    except Exception:  # pylint: disable=broad-exception-caught  # this ccc answers
        pass


def main(argv: list[str] | None = None) -> int:
    """Console entry point of ``ccc`` (and ``python -m command_center``)."""
    if argv is None:  # a call from inside another program must never replace that program
        _pass_on(sys.argv[1:])
    args = sys.argv[1:] if argv is None else list(argv)
    call = callcount.start(args, _app_home)
    try:
        return _run(args)
    finally:
        callcount.finish(call)


def _run(args: list[str]) -> int:
    """Answer *args* from a fast path, else from the full ``cli``."""
    serve = {
        "aim": _serve_aim,
        "statusline": _serve_statusline,
        **dict.fromkeys(BRIDGE_COMMANDS, _serve_bridge),
    }.get(args[0] if args else "")
    if serve is not None and not _fastpath_disabled():
        try:
            return brokenpipe.guard(lambda: serve(args))
        except _Unsupported:
            pass  # nothing was written: the full CLI answers the same argv
    if args[:1] == ["ls"]:
        # The live rows' background-task check waits on a ``ps`` child deep in the pass:
        # start it now so it overlaps the imports and table reads (tp#3541).
        from . import psprefetch  # pylint: disable=import-outside-toplevel

        psprefetch.start()
    # cli imports this module for the shared parser builder; the cycle is lazy on purpose.
    from .cli import main as cli_main  # pylint: disable=cyclic-import

    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
