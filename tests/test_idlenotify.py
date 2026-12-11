"""`ti` / `ccc toggle-idle` flip Claude Code's `agentPushNotifEnabled` safely.

Covers the read/toggle/force paths, byte-preserving surgical edits, the
absent-key JSON fallback, and — critically — that a stow-managed symlink at
``~/.claude/settings.json`` is written *through* (never replaced by a plain file).
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from command_center import config, idlenotify


@pytest.fixture(autouse=True)
def _claude_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point CLAUDE_HOME at a tmp dir so settings.json is a throwaway file."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    return tmp_path


def _write_settings(home: Path, text: str) -> Path:
    path = home / "settings.json"
    path.write_text(text, encoding="utf-8")
    return path


def test_is_enabled_reads_the_flag(_claude_home: Path) -> None:
    _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": True}))
    assert idlenotify.is_enabled() is True
    _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": False}))
    assert idlenotify.is_enabled() is False


def test_missing_file_or_key_defaults_on(_claude_home: Path) -> None:
    # No file at all → treated as ON (so a first press mutes).
    assert idlenotify.is_enabled() is True
    # File present but key absent → also ON.
    _write_settings(_claude_home, json.dumps({"other": 1}))
    assert idlenotify.is_enabled() is True


def test_toggle_flips_and_returns_new_state(_claude_home: Path) -> None:
    _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": True}))
    assert idlenotify.toggle() is False
    assert idlenotify.is_enabled() is False
    assert idlenotify.toggle() is True
    assert idlenotify.is_enabled() is True


def test_set_enabled_forces_state(_claude_home: Path) -> None:
    _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": True}))
    idlenotify.set_enabled(False)
    assert idlenotify.is_enabled() is False
    idlenotify.set_enabled(True)
    assert idlenotify.is_enabled() is True


def test_surgical_edit_preserves_other_keys_and_formatting(_claude_home: Path) -> None:
    """Only the one boolean token changes; the rest of the file is byte-identical."""
    original = (
        "{\n"
        '  "agentPushNotifEnabled": true,\n'
        '  "hooks": {"Stop": ["keep me exactly as-is"]},\n'
        '  "trailingKey": 42\n'
        "}\n"
    )
    path = _write_settings(_claude_home, original)
    idlenotify.set_enabled(False)
    updated = path.read_text(encoding="utf-8")
    assert updated == original.replace(
        '"agentPushNotifEnabled": true', '"agentPushNotifEnabled": false'
    )
    # Still valid JSON with everything else intact.
    data = json.loads(updated)
    assert data["hooks"] == {"Stop": ["keep me exactly as-is"]}
    assert data["trailingKey"] == 42


def test_absent_key_inserted_via_json_fallback(_claude_home: Path) -> None:
    path = _write_settings(_claude_home, json.dumps({"other": 1}))
    idlenotify.set_enabled(False)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"other": 1, "agentPushNotifEnabled": False}


def test_write_through_symlink_keeps_the_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stow-style symlink must survive the atomic write (write the target, keep the link)."""
    home = tmp_path / "claude_home"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(home))

    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir(parents=True)
    real.write_text(json.dumps({"agentPushNotifEnabled": True}) + "\n", encoding="utf-8")

    link = home / "settings.json"
    link.symlink_to(real)

    idlenotify.set_enabled(False)

    assert link.is_symlink(), "the symlink was replaced by a regular file"
    assert link.resolve() == real
    assert json.loads(real.read_text(encoding="utf-8"))["agentPushNotifEnabled"] is False


# ------------------------------- overlay mode -------------------------------- #
@pytest.fixture(name="overlay")
def fixture_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``idle_overlay_path`` set to a not-yet-existing file in a not-yet-existing dir."""
    path = tmp_path / "state" / "runtime-settings.json"
    cfg = config.Config(idle_overlay_path=str(path))
    monkeypatch.setattr(idlenotify.config, "load_config", lambda: cfg)
    return path


def test_overlay_toggle_writes_only_the_overlay(_claude_home: Path, overlay: Path) -> None:
    """The toggle writes the overlay (0600, allowlisted key only), never settings.json."""
    original = '{\n  "agentPushNotifEnabled": true,\n  "hooks": {}\n}\n'
    settings = _write_settings(_claude_home, original)
    assert idlenotify.toggle() is False
    assert json.loads(overlay.read_text(encoding="utf-8")) == {"agentPushNotifEnabled": False}
    assert stat.S_IMODE(overlay.stat().st_mode) == 0o600
    assert idlenotify.is_enabled() is False
    assert idlenotify.toggle() is True
    assert idlenotify.is_enabled() is True
    idlenotify.set_enabled(False)
    assert idlenotify.is_enabled() is False
    assert settings.read_text(encoding="utf-8") == original  # untouched, byte for byte
    assert sorted(p.name for p in overlay.parent.iterdir()) == [overlay.name]  # no temp left


@pytest.mark.usefixtures("overlay")
def test_overlay_never_writes_a_readonly_settings_file(_claude_home: Path) -> None:
    """A read-only (declared) settings.json is no obstacle: it is never opened for writing."""
    store = _claude_home / "declared"
    store.mkdir()
    real = store / "settings.json"
    real.write_text(json.dumps({"agentPushNotifEnabled": True}), encoding="utf-8")
    real.chmod(0o444)
    store.chmod(0o555)
    try:
        (_claude_home / "settings.json").symlink_to(real)
        assert idlenotify.toggle() is False
        assert json.loads(real.read_text(encoding="utf-8")) == {"agentPushNotifEnabled": True}
    finally:
        store.chmod(0o755)
    assert idlenotify.is_enabled() is False


def test_no_overlay_file_means_the_account_file_decides(_claude_home: Path, overlay: Path) -> None:
    assert not overlay.exists()
    _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": False}))
    assert idlenotify.is_enabled() is False
    _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": True}))
    assert idlenotify.is_enabled() is True
    assert idlenotify.reach_note() == (
        "new sessions started through the claude wrapper; others use the declared value true"
    )


def test_overlay_keys_outside_the_allowlist_are_ignored(_claude_home: Path, overlay: Path) -> None:
    """Foreign keys are ignored on read and dropped on write; a wrong type is no value."""
    _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": True}))
    overlay.parent.mkdir(parents=True)
    overlay.write_text(
        json.dumps({"agentPushNotifEnabled": "no", "hooks": {"Stop": []}}), encoding="utf-8"
    )
    assert idlenotify.is_enabled() is True  # "no" is not a bool: the declared value decides
    assert not idlenotify.read_overlay(overlay)
    assert not idlenotify.overlay_is_clean(overlay)
    idlenotify.set_enabled(False)
    assert json.loads(overlay.read_text(encoding="utf-8")) == {"agentPushNotifEnabled": False}
    assert idlenotify.overlay_is_clean(overlay)
    with pytest.raises(ValueError):
        idlenotify.write_overlay(overlay, {"hooks": {}})


def test_cli_toggle_idle_says_what_the_overlay_reaches(
    _claude_home: Path, overlay: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import cli

    settings = _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": True}))
    assert cli.main(["toggle-idle"]) == 0
    out = capsys.readouterr().out
    assert "OFF" in out
    assert (
        "new sessions started through the claude wrapper; others use the declared value true"
    ) in out
    assert json.loads(overlay.read_text(encoding="utf-8")) == {"agentPushNotifEnabled": False}
    assert json.loads(settings.read_text(encoding="utf-8")) == {"agentPushNotifEnabled": True}


def test_key_unset_behaves_as_today(_claude_home: Path, tmp_path: Path) -> None:
    """``idle_overlay_path`` "" (default): settings.json is written, no overlay, no note."""
    assert config.Config().idle_overlay_path == ""
    path = _write_settings(_claude_home, json.dumps({"agentPushNotifEnabled": True}))
    assert idlenotify.overlay_path() is None
    assert idlenotify.toggle() is False
    assert json.loads(path.read_text(encoding="utf-8")) == {"agentPushNotifEnabled": False}
    assert idlenotify.reach_note() is None
    assert idlenotify.target_path() == path
    assert not list(tmp_path.rglob("runtime-settings.json"))
