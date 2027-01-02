"""A fake of the tp commands behind a reboot reservation (``tp handoff -R``, ``-x``,
``held``, ``log``), with the replies of the installed tp (``tests/test_tp_contract.py``).

Every source holds one ticket when it is first asked about (``tickets``: name -> holder);
``-R`` moves what it holds, ``-x`` takes back what that transfer moved, and ``rows`` is each
ticket's log. ``slots`` is the handover under way per source. Knobs inject the failures ccc
must survive: tp missing, a write committed whose reply is lost, a plain failure, a refusal,
a handover older than tp keeps it."""

from __future__ import annotations

import dataclasses
import json
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from command_center.reboot_reservations import Reservations

#: tp's answer to every command on a Mac without a tp database (``(code, out, err)``).
NO_DATABASE = (
    3,
    '{"schema_version":2,"ok":false,"error":{"kind":"io",'
    '"text":"no store at /nonexistent/tp/tp.sqlite3"}}\n',
    "tp handoff: no store at /nonexistent/tp/tp.sqlite3\n",
)


@dataclasses.dataclass
class FakeTp:  # pylint: disable=too-many-instance-attributes  # one knob per failure
    now: Callable[[], datetime]
    slots: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    calls: list[list[str]] = dataclasses.field(default_factory=list)
    #: Ticket name -> the session that holds it (``""`` = nobody), and its log, newest first.
    tickets: dict[str, str] = dataclasses.field(default_factory=dict)
    rows: dict[str, list[dict[str, Any]]] = dataclasses.field(default_factory=dict)
    #: tp is not installed (every call raises ``FileNotFoundError``).
    down: bool = False
    #: This Mac has no tp database: every call is refused with tp's own line.
    absent: bool = False
    #: The next N handoff calls commit their write, then the reply is lost (a timeout).
    lose_reply: int = 0
    #: The next N handoff calls fail (exit 2) without writing anything.
    fail: int = 0
    #: A reserve is refused with this stderr (exit 1), nothing written.
    refuse: str = ""
    #: A reserve is as old as tp lets one become.
    expired: bool = False
    _seen: set[str] = dataclasses.field(default_factory=set)

    def run(  # pylint: disable=too-many-branches  # one per knob
        self, argv: list[str], timeout: float, lock_fd: int
    ) -> tuple[int, str, str]:
        del lock_fd
        assert timeout > 0
        self.calls.append(list(argv))
        if self.down:
            raise FileNotFoundError("tp not found on PATH")
        if self.absent:
            return NO_DATABASE
        assert argv[-1] == "-j", argv
        if argv[0] == "log":
            return 0, json.dumps({"schema_version": 2, "items": self.rows[argv[1]]}), ""
        if argv[0] == "held":
            items = [
                {"session": sid, "items": [{"name": n, "holder": sid} for n in self.holds(sid)]}
                for sid in argv[argv.index("-S") + 1].split(",")
            ]
            return 0, json.dumps({"schema_version": 2, "items": items}), ""
        assert argv[0] == "handoff", argv
        if self.fail:
            self.fail -= 1
            return 2, "", "error: database is locked"
        old, new = argv[argv.index("-S") + 1], argv[argv.index("-t") + 1]
        tid = argv[argv.index("-R") + 1]
        if "-x" in argv:
            moved = [n for n in self.rows if self._under_way(n) == tid]
            for name in moved:
                self.change(name, "handoff", old, back=tid)
            if self.slots.get(old, {}).get("transfer") == tid:
                del self.slots[old]
        else:
            if self.refuse:
                return 1, "", self.refuse
            moved = self.holds(old)
            for name in moved:
                self.change(name, "handoff", new, transfer=tid)
            if moved:
                at = self.rows[moved[0]][0]["at"]
                self.slots[old] = {"transfer": tid, "to": new, "at": at}
        if self.lose_reply:
            self.lose_reply -= 1
            raise subprocess.TimeoutExpired(argv, timeout)
        results = [{"ok": True, "name": name, "changed": True} for name in moved]
        out = {"schema_version": 2, "ok": True, "changed": bool(moved), "results": results}
        return 0, json.dumps(out), ""

    def holds(self, sid: str) -> list[str]:
        """The tickets of *sid*; a session nobody handed anything to starts with one."""
        if sid not in self._seen:
            self._seen.add(sid)
            if sid not in self.tickets.values() and not any(
                slot["to"] == sid for slot in self.slots.values()
            ):
                self.give(sid)
        return [name for name, holder in self.tickets.items() if holder == sid]

    def give(self, sid: str) -> str:
        """*sid* claims a new ticket; its name."""
        self._seen.add(sid)
        name = str(len(self.tickets) + 1)
        self.tickets[name], self.rows[name] = "", []
        self.change(name, "claim", sid)
        return name

    def change(self, name: str, verb: str, holder: str, **diff: Any) -> None:
        """A new holder of ticket *name* (``""`` = nobody), and its log row."""
        at = self.now() - timedelta(hours=25 if self.expired else 0)
        diff["holder"] = [self.tickets[name] or None, holder or None]
        self.rows[name].insert(0, {"at": at.isoformat(), "verb": verb, "diff": diff})
        self.tickets[name] = holder

    def _under_way(self, name: str) -> str:
        """The transfer whose target holds ticket *name* and has not started yet."""
        return str(self.rows[name][0]["diff"].get("transfer") or "")

    def accept(self, old: str) -> None:
        """The target runs: tp's next tick drops the transfer, the tickets are its own."""
        slot = self.slots.pop(old)
        for name, rows in self.rows.items():
            if self._under_way(name) == slot["transfer"]:
                row = {"verb": "tick", "diff": {"transfer": ["open", None]}}
                rows.insert(0, {"at": self.now().isoformat(), **row})

    def _handoffs(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] == "handoff"]

    def releases(self) -> list[list[str]]:
        return [c for c in self._handoffs() if "-x" in c]

    def reserves(self) -> list[list[str]]:
        return [c for c in self._handoffs() if "-x" not in c]

    def reservations(self) -> Reservations:
        return Reservations(runner=self.run, now=self.now)
