#!/usr/bin/env python3
"""Is there a tp database on this Mac at all? (tp#3247 B18)

tp keeps ONE database, on one Mac. On any other Mac every tp command stops before its verb
with exit 3 and one stderr line naming the path it looked at. Then no
dispatcher can run here, no launch can exist and no session can hold a tp item: there is
nothing to hold, to census or to reserve. :func:`missing` recognises exactly that; every other
failure (tp not installed, a timeout, a locked or damaged database, any other refusal) is not
it, and the caller stays strict.

tp has no exit code of its own for this (3 is every failed read or write), so the signal is
four facts together: exit 3, tp's refusal as the ONLY stderr line, a stdout that is empty or
(with ``-j``) the same refusal as JSON, and the file system: the named file does not exist and
nothing beside it shows that it ever did (its WAL files, tp's ``backup`` folder). A Mac that
LOST its database gives the same tp answer; the last fact refuses it.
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
from pathlib import Path

#: The detail a caller reports for it (compared by equality, never searched for).
MISSING = "no tp database on this Mac"

_REFUSAL = re.compile(
    r"tp(?: [a-z-]+)?: (?P<text>no store at (?P<path>/.+/tp\.sqlite3)"
    r"(?:; the tickets live on the Mac \S+)?)"
)


def _never_here(path: Path) -> bool:
    """*path* does not exist and its folder holds no trace of a lost database."""
    try:
        names = os.listdir(path.parent)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not any(n == "backup" or n.startswith(path.name) for n in names)


def _says_only(out: str, text: str) -> bool:
    """stdout is empty, or the JSON form of the refusal *text* and nothing else."""
    if not out.strip():
        return True
    try:
        doc = json.loads(out)
    except ValueError:
        return False
    return isinstance(doc, dict) and doc.get("error") == {"kind": "io", "text": text}


def missing(code: int, out: str, err: str) -> bool:
    """Does this answer of a tp command prove that this Mac has no tp database?"""
    found = _REFUSAL.fullmatch((err or "").strip())
    if code != 3 or found is None or not _says_only(out or "", found["text"]):
        return False
    return _never_here(Path(found["path"]))
