#!/usr/bin/env python3
"""The true place of a file: one answer for every way to name it.

A file can be named in another case, through a link inside its repo or through a link from
elsewhere. Its true path has every link followed, and each part that exists is spelled as the
disk spells it. A part that does not exist (a new file, a removed folder, a link that points
nowhere) stays as it was named; its letters are then compared without their case, if the
volume it would be on ignores case (the macOS default).

Another program takes locks on the same store by the same rule: see tests/core_rules.toml.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import os
import sys
from dataclasses import dataclass

_PC_CASE_SENSITIVE = 11  # <sys/unistd.h> of macOS; Python has no name for it


@dataclass(frozen=True)
class LockPlace:
    """What the lock of a file is looked up and written by."""

    path: str  # as named
    identity: tuple[str, str]  # repo id and path below the checkout, of the name
    true_path: str
    true_identity: tuple[str, str]
    missing: str  # the end of true_path that is not there and has no case; "" else

    def rows(self) -> list[tuple[str, str, str]]:
        """``(file_path, repo_key, repo_rel)`` of each row a lock consists of: the name, and
        the true path unless the repo identity of the name says the same."""
        rows = [(self.path, *self.identity)]
        if self.true_path != self.path and (
            not self.identity[0] or self.identity != self.true_identity
        ):
            rows.append((self.true_path, *self.true_identity))
        return rows

    def same_file(self, other: LockPlace) -> bool:
        """Whether both name one file, by the true path or by its place in the repo."""
        here, there = (
            (place.true_path, *place.true_identity)
            if not place.missing
            else (_plain(place.true_path), place.true_identity[0], _plain(place.true_identity[1]))
            for place in (self, other)
        )
        return here[0] == there[0] or (here[1] != "" and here[1:] == there[1:])


def _plain(name: str) -> str:
    """Without the case of the letters a-z, the only ones SQLite's NOCASE compares so."""
    return os.fsdecode(os.fsencode(name).lower())


def true_path(path: str) -> tuple[str, str]:
    """The true path of *path* and its end that does not exist, "" where case counts."""
    try:
        real = os.path.realpath(os.path.expanduser(path))
        if sys.platform != "darwin":
            return real, ""
        return _as_on_disk(real)
    except (OSError, ValueError):
        return path, ""


def _as_on_disk(real: str) -> tuple[str, str]:
    import ctypes  # pylint: disable=import-outside-toplevel  # only an edit hook needs it

    spell = ctypes.CDLL(None).realpath  # unlike Python's, it gives the letters on disk
    spell.restype = ctypes.c_void_p
    found = ctypes.create_string_buffer(1025)  # PATH_MAX and the end
    there, missing = real, ""
    while not spell(os.fsencode(there), found):
        there, name = os.path.split(there)
        missing = os.path.join(name, missing) if missing else name
        if not name:
            return real, ""
    there = os.fsdecode(found.value)
    full = os.path.join(there, missing) if missing else there
    return full, "" if os.pathconf(there, _PC_CASE_SENSITIVE) else missing
