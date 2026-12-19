"""Shared probes of the doctor tests (``test_doctor*.py``).

Its ``doctor_env`` fixture reaches the tests through ``pytest_plugins`` in ``conftest.py``;
each module requests it with ``pytestmark``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from command_center import config, doctor, external_deps


@pytest.fixture(name="doctor_env")
def _doctor_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    # Keep the daemon section deterministic across platforms.
    from command_center import launchd

    monkeypatch.setattr(launchd, "is_loaded", lambda: False)
    monkeypatch.setattr(launchd, "is_installed", lambda: False)
    # Never read this machine's real Automation store: the Terminal section must be −
    # ("unreadable") unless a test points it at a fake TCC.db of its own.
    monkeypatch.setattr(doctor, "_TCC_DB", tmp_path / "no-such-TCC.db")
    # A machine that really carries a managed-settings file must not flip the Stop-hook
    # coverage check to "cannot prove coverage" in these tests.
    monkeypatch.setattr(doctor, "_MANAGED_SETTINGS_DARWIN", tmp_path / "no-managed.json")
    monkeypatch.setattr(doctor, "_MANAGED_SETTINGS_POSIX", tmp_path / "no-managed.json")
    # The await probe CLIs: never this machine's real zoho-api.py / slack_api.py, and never
    # its real await sources. Tests opt back in with `real_await_deps` + an env override.
    monkeypatch.delenv("ZOHO_API_BIN", raising=False)
    monkeypatch.delenv("SLACK_API_BIN", raising=False)
    monkeypatch.setattr(
        external_deps, "await_dep_path", lambda _name: external_deps.DepPath(None, "not found")
    )
    monkeypatch.setattr(config, "db_path", lambda: tmp_path / "doctor-state.db")
    # The pytest shell's own terminal must not raise the Ghostty mismatch row.
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.delenv("GHOSTTY_RESOURCES_DIR", raising=False)


def _which_factory(present: set[str]):
    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in present else None

    return fake_which


def _statuses(section: doctor.Section) -> dict[str, str]:
    return {c.label: c.status for c in section.checks}


def _feat(cfg: config.Config, label: str) -> str:
    """Status of a single feature check, by label."""
    return _statuses(doctor._section_features(cfg))[label]


# ------------------------- Terminal section (tp#90) ------------------------- #
def _tcc_db(path: Path, rows: list[tuple[str, str, int, int, str]]) -> Path:
    """A fake TCC.db with only the columns the doctor reads."""
    import sqlite3

    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE access (service TEXT, client TEXT, client_type INTEGER, "
        "auth_value INTEGER, indirect_object_identifier TEXT)"
    )
    conn.executemany("INSERT INTO access VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return path


_AE, _ITERM = "kTCCServiceAppleEvents", "com.googlecode.iterm2"
