"""The owner's program for tests: a stand-in with its ``session`` verbs, or the real one.

Run as a script this file IS the stand-in: it answers ``session VERB … -j`` for the store
``TP_DB_PATH`` with the outcome words, the JSON and the exit codes ccc relies on, applying the
rules ccc itself wrote below the views (:class:`shared_store.SharedStore`).

With ``CCC_TEST_OWNER_PROGRAM`` (the built program) and ``CCC_TEST_OWNER_SQL`` (its folder
with ``tables.sql`` and ``rules.sql``) every test also runs against the real program and a
store built from those files.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# pylint: disable=wrong-import-position  # run as a script it first finds the package
from command_center import shared_store

PROGRAM_ENV = "CCC_TEST_OWNER_PROGRAM"
SQL_ENV = "CCC_TEST_OWNER_SQL"
META = {
    "ccc_shared_schema": "1",
    "holder_authority": "session",
    "holder_authority_epoch": "1",
    "backend": "sqlite",
}
#: Notes each call (caller, store, arguments); a line in the file ``busy`` costs one call: 75.
WRAPPER = """#!/bin/sh
printf '%s|%s|%s\\n' "$TP_CALLER" "$TP_DB_PATH" "$*" >> {calls}
if [ -s {busy} ]; then
  tail -n +2 {busy} > {busy}.new; mv {busy}.new {busy}
  echo 'the store is busy' >&2; exit 75
fi
exec {program} "$@"
"""


def real_program() -> bool:
    """True when the environment names the real program and its SQL."""
    return bool(os.environ.get(PROGRAM_ENV) and os.environ.get(SQL_ENV))


def install(folder: Path, *, real: bool) -> Path:
    """The program of a test in *folder*: a script that notes its calls in ``calls``."""
    folder.mkdir(parents=True, exist_ok=True)
    program = [os.environ[PROGRAM_ENV]] if real else [sys.executable, str(Path(__file__).resolve())]
    script = folder / "tp"
    script.write_text(
        WRAPPER.format(
            calls=shlex.quote(str(folder / "calls")),
            busy=shlex.quote(str(folder / "busy")),
            program=shlex.join(program),
        ),
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def build_real(path: Path, claims: dict[int, str]) -> Path:
    """An empty store from the owner's SQL files with the open *claims* (ticket → session)."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    for name in ("tables.sql", "rules.sql"):
        conn.executescript((Path(os.environ[SQL_ENV]) / name).read_text(encoding="utf-8"))
    conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", META.items())
    for ticket, session in claims.items():
        conn.execute(
            "INSERT INTO ticket(id, title, repo, created, updated) VALUES (?, 't', 'r', 1, 1)",
            (ticket,),
        )
        conn.execute(
            "INSERT INTO claim(ticket, session, since) VALUES (?, ?, 1)", (ticket, session)
        )
    conn.execute("INSERT INTO change(at, verb, diff) VALUES (1, 'import', '{}')")
    conn.commit()
    conn.execute("PRAGMA user_version = 1000")
    conn.close()
    return path


# --------------------------------------------------------------------------- #
# the stand-in
# --------------------------------------------------------------------------- #
class _Rules(shared_store.SharedStore):
    """ccc's own rules, applied by "the owner": on a file with views."""

    def _still_mine(self) -> None:
        """The owner may write it."""

    @staticmethod
    def _holds_obligation(conn: sqlite3.Connection, sid: str) -> bool:
        """An open claim on a ticket or a step."""
        row = conn.execute(
            "SELECT 1 FROM core_claim_v1 WHERE session = ? AND ended IS NULL LIMIT 1", (sid,)
        ).fetchone()
        return row is not None

    def write(self, op: str, fn: Any) -> Any:
        """A refusal goes up to :func:`main` instead of into a log."""
        with self._tx(op) as conn:
            return fn(conn)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(exit_on_error=False)
    parser.add_argument("session", choices=["session"])
    verbs = parser.add_subparsers(dest="verb", required=True)
    forms: dict[str, tuple[list[str], str, str]] = {
        "start": (["sid"], "HfdE", "r"),
        "end": (["sid"], "riE", ""),
        "reserve": (["op"], "ftkdE", "ice"),
        "committing": (["op"], "E", ""),
        "commit": (["op"], "dE", "e"),
        "settle": (["op", "state"], "E", ""),
        "epoch": (["epoch"], "", ""),
    }
    for verb, (words, values, flags) in forms.items():
        sub = verbs.add_parser(verb)
        for word in words:
            sub.add_argument(word)
        if verb == "epoch":
            sub.add_argument("ops", nargs="*")
        for letter in values:
            sub.add_argument(f"-{letter}")
        for letter in f"{flags}j":
            sub.add_argument(f"-{letter}", action="store_true")
    return parser


def _commit(s: _Rules, op_id: str, now: int, cwd: str | None, ends: bool) -> dict[str, Any]:
    outcome = str(s.commit(op_id, now, cwd=cwd or ""))
    op = s.op(op_id)
    ended = bool(
        ends and outcome == "accepted" and op and s.end(op.source_session, now, "handed_off")
    )
    return {"outcome": outcome, "changed": outcome == "accepted", "op": op, "source_ended": ended}


def _start(s: _Rules, args: argparse.Namespace, now: int) -> dict[str, Any]:
    if args.r:
        got = s.resume(args.sid, now, "stand-in")
        return {"outcome": "unknown" if got is None else "resumed", "changed": got is not None}
    known, coming = s.session_row(args.sid), s.pending_for_target(args.sid)
    wrote = s.start_root(
        args.sid,
        now,
        cwd=args.d or "",
        forked_from=args.f,
        kind="headless" if args.H else "ccc",
        thread_id=f"run:{args.H}" if args.H else None,
    )
    word = "already" if known is not None else "pending" if coming else "started"
    return {"outcome": word, "changed": bool(wrote)}


def _end(s: _Rules, args: argparse.Namespace, now: int) -> dict[str, Any]:
    row = s.session_row(args.sid)
    if row is None:
        return {"outcome": "unknown", "changed": False}
    if args.i is not None and int(args.i) != int(row["incarnation"]):
        return {"outcome": "other", "changed": False}
    wrote = s.end(args.sid, now, args.r)
    return {"outcome": "ended" if wrote else "already", "changed": bool(wrote)}


def _reserve(s: _Rules, args: argparse.Namespace, now: int) -> dict[str, Any]:
    fresh = s.op(args.op) is None
    res = s.reserve(args.f, args.t, args.k, now, op_id=args.op, inherit_close=args.i)
    assert res is not None
    if res.status == "lost" or not args.c:
        won = {"winner": res.winner} if res.status == "lost" else {}
        return {"outcome": res.status, "changed": fresh and not won, "op": res.op, **won}
    return _commit(s, args.op, now, args.d, args.e)


def _do(s: _Rules, args: argparse.Namespace) -> dict[str, Any]:
    now = shared_store.now_ms()
    if args.verb == "start":
        return _start(s, args, now)
    if args.verb == "end":
        return _end(s, args, now)
    if args.verb == "reserve":
        return _reserve(s, args, now)
    if args.verb == "epoch":
        settled = s.acknowledge_epoch(args.epoch, args.ops, now)
        return {"outcome": "acknowledged", "changed": settled > 0, "settled": settled}
    if args.verb == "commit":
        return _commit(s, args.op, now, args.d, args.e)
    moved = s.settle(args.op, args.state, now) if args.verb == "settle" else None
    if args.verb == "committing":
        moved = s.mark_committing(args.op, now)
    op = s.op(args.op)
    return {"outcome": op.state if op else "missing", "changed": bool(moved), "op": op}


def main(argv: list[str]) -> int:
    """One call of the stand-in."""
    args = _parser().parse_args(argv)
    private = sqlite3.connect(":memory:")
    s = _Rules(Path(os.environ["TP_DB_PATH"]), busy_ms=100, private=private)
    with s:
        if getattr(args, "E", None):
            s.pin_epoch(args.E)
        try:
            answer = _do(s, args)
        except (shared_store.Refused, sqlite3.OperationalError) as exc:
            busy = "locked" in str(exc) or "maintenance" in str(exc)
            error = {"kind": "busy" if busy else "refused", "text": str(exc)}
            print(json.dumps({"ok": False, "error": error}))
            return 75 if busy else 1
        for key in ("op", "winner"):
            if answer.get(key) is not None:
                answer[key] = asdict(answer[key])
        if args.verb in ("start", "end") and (row := s.session_row(args.sid)) is not None:
            keys = ("thread_id", "generation", "incarnation")
            answer["session"] = {key: row[key] for key in keys}
        print(json.dumps({"ok": True, "epoch": s.store_epoch(), **answer}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
