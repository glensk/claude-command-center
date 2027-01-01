"""Only a Mac that never had a tp database counts as one without a dispatcher."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from command_center import reboot_resume as rr
from command_center import tp_database
from command_center import update_window as uw


def _refusal(db: Path) -> str:
    return f"no store at {db}; the tickets live on the Mac another-mac"


def _as_json(text: str) -> str:
    return json.dumps({"ok": False, "error": {"kind": "io", "text": text}})


def _no_folder(db: Path) -> None:
    del db


def _empty_file(db: Path) -> None:
    db.parent.mkdir()
    db.touch()


def _lost(db: Path) -> None:
    (db.parent / "backup").mkdir(parents=True)


def _wal_left(db: Path) -> None:
    db.parent.mkdir()
    Path(f"{db}-wal").touch()


@pytest.mark.parametrize(
    ("disk", "answer", "missing"),
    [
        (_no_folder, {}, True),
        (lambda db: db.parent.mkdir(), {}, True),
        (_empty_file, {}, False),
        (_lost, {}, False),
        (_wal_left, {}, False),
        (_no_folder, {"stdout": ""}, True),
        (_no_folder, {"returncode": 1}, False),
        (_no_folder, {"stdout": "{}"}, False),
        (_no_folder, {"stdout": _as_json("the store is being switched")}, False),
        (_no_folder, {"stderr": "tp hold: the store is being switched"}, False),
        (_no_folder, {"stderr": "Traceback\ntp hold: {line}"}, False),
        (_no_folder, None, False),
    ],
)
def test_the_hold_names_a_missing_database_only_when_it_was_never_there(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disk: Callable[[Path], None],
    answer: dict[str, Any] | None,
    missing: bool,
) -> None:
    """A lost, locked or timed-out database must never look like a Mac without one."""
    db = tmp_path / "tp" / "tp.sqlite3"
    disk(db)
    line = _refusal(db)

    def run(*_argv: str) -> tuple[subprocess.CompletedProcess[str] | None, str]:
        if answer is None:
            return None, "tp failed: TimeoutExpired"
        given = {
            "returncode": 3,
            "stdout": _as_json(line),
            "stderr": f"tp hold: {line}\n",
            **answer,
        }
        given["stderr"] = given["stderr"].replace("{line}", line)
        return subprocess.CompletedProcess(["tp"], **given), ""

    monkeypatch.setattr(rr, "run_tp_hold", run)
    token, detail = uw._default_hold(  # pylint: disable=protected-access
        datetime(2026, 12, 10, tzinfo=UTC), "x"
    )
    assert token is None and (detail == tp_database.MISSING) is missing
