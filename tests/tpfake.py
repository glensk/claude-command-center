"""A one-slot fake of tp's reboot reservation (``tp handoff -R``, tp#3247 B5e) for B5i.

tp keeps ONE reservation per source (``slots``); a second reserve replaces it, a retry of
the same transfer and target keeps the first ``at``; ``-x`` removes only its own transfer's
(``none`` when there is none, exit 1 "belongs to transfer X" for another's). Knobs inject
the failures ccc must survive: tp missing, a write committed whose reply is lost, a plain
failure, a refusal, an already expired reply."""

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
    #: tp is not installed (every call raises ``FileNotFoundError``).
    down: bool = False
    #: This Mac has no tp database: every call is refused with tp's own line.
    absent: bool = False
    #: The next N calls commit their write, then the reply is lost (a timeout).
    lose_reply: int = 0
    #: The next N calls fail (exit 2) without writing anything.
    fail: int = 0
    #: A reserve is refused with this stderr (exit 1), nothing written.
    refuse: str = ""
    #: A reserve's reply carries an ``expires`` already in the past.
    expired: bool = False

    def run(self, argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
        del lock_fd
        assert timeout > 0
        self.calls.append(list(argv))
        if self.down:
            raise FileNotFoundError("tp not found on PATH")
        if self.absent:
            return NO_DATABASE
        if self.fail:
            self.fail -= 1
            return 2, "", "error: database is locked"
        assert argv[0] == "handoff" and "-j" in argv, argv
        old, new = argv[argv.index("-S") + 1], argv[argv.index("-t") + 1]
        tid = argv[argv.index("-R") + 1]
        if "-x" in argv:
            doc = self.slots.get(old)
            if doc is not None and doc["transfer"] != tid:
                return (
                    1,
                    "",
                    f"tp handoff: refused — {old[:8]}'s reboot reservation belongs to "
                    f"transfer {doc['transfer']}, not {tid}; kept",
                )
            what = "none" if doc is None else "released"
            self.slots.pop(old, None)
            out: dict[str, Any] = {"ok": True, "dry_run": False, "released": what}
        else:
            if self.refuse:
                return 1, "", self.refuse
            gen = argv[argv.index("-g") + 1] if "-g" in argv else None
            earlier = self.slots.get(old)
            same = earlier is not None and earlier["transfer"] == tid and earlier["to"] == new
            at = earlier["at"] if same and earlier is not None else self.now().isoformat()
            expires = datetime.fromisoformat(at) + timedelta(days=7)
            if self.expired:
                expires = self.now() - timedelta(hours=1)
            doc = {
                "kind": "reboot",
                "from": old,
                "to": new,
                "at": at,
                "expires": expires.isoformat(),
                "transfer": tid,
                "generation": gen,
                "boxes_done": [],
                "ledger": "ok",
            }
            self.slots[old] = doc
            out = {"ok": True, "dry_run": False, "reservation": doc}
        if self.lose_reply:
            self.lose_reply -= 1
            raise subprocess.TimeoutExpired(argv, timeout)
        return 0, json.dumps(out, indent=2), ""

    def accept(self, old: str, *, ledger_error: bool = False) -> None:
        """The target's ``tp handoff -S OLD -t NEW``: consumes the reservation, or keeps it
        when the Boxes-done ledger write failed (tp retries the carry)."""
        if not ledger_error:
            self.slots.pop(old, None)

    def releases(self) -> list[list[str]]:
        return [c for c in self.calls if "-x" in c]

    def reserves(self) -> list[list[str]]:
        return [c for c in self.calls if "-x" not in c]

    def reservations(self) -> Reservations:
        return Reservations(runner=self.run, now=self.now)
