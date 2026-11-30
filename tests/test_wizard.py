"""``ccc init`` — the first-run wizard.

Covers the consent-group ↔ ``INERT_DEFAULT_KEYS`` drift guard, the non-TTY exit-3
contract, what ``-y`` / ``-m`` write to a temp CLAUDE_HOME, and the ``-f`` backup-on-force
path. The installers are stubbed so ``run`` never touches the real machine (no launchd,
no settings.json, no vault writes).
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from command_center import (
    config,
    doctor,
    install,
    install_commands,
    launchd,
    obsidian,
    shell_install,
    wizard,
)


@pytest.fixture(autouse=True)
def _claude_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude"))
    return tmp_path / "claude"


@pytest.fixture(autouse=True)
def _no_scrubber(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never probe the developer's real PATH for a scrubber (the answer differs per machine).

    Tests that need one resolvable re-patch ``scrubber_status`` themselves.
    """
    monkeypatch.setattr(wizard, "scrubber_status", lambda: (None, "no scrubber (test stub)"))


@pytest.fixture
def _stub_installers(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Neutralise every side-effecting installer the wizard may call."""
    calls: dict[str, int] = {}

    def rec(name: str):
        def _f(*_a, **_k) -> int:
            calls[name] = calls.get(name, 0) + 1
            return 0

        return _f

    monkeypatch.setattr(install, "install_hooks", rec("hooks"))
    monkeypatch.setattr(install, "install_statusline", rec("statusline"))
    monkeypatch.setattr(install_commands, "run", rec("commands"))
    monkeypatch.setattr(obsidian, "run_setup", rec("obsidian"))
    monkeypatch.setattr(launchd, "install", rec("daemon"))
    monkeypatch.setattr(shell_install, "install", rec("shell"))
    monkeypatch.setattr(doctor, "run", rec("doctor"))
    return calls


def _args(**kw) -> SimpleNamespace:
    base = {"yes": False, "minimal": False, "vault_root": None, "force": False}
    base.update(kw)
    return SimpleNamespace(**base)


def _load(home: Path) -> dict:
    return tomllib.loads((home / "command-center" / "config.toml").read_text(encoding="utf-8"))


# ------------------------------ consent-group drift guard ------------------------------ #
def test_consent_groups_cover_every_inert_key() -> None:
    mapped = (
        set(wizard.GROUP_A_CHECKERS)
        | set(wizard.GROUP_B_VAULT)
        | set(wizard.GROUP_S_LAUNCH_CHECK)
        | set(wizard.GROUP_C)
        | set(wizard.UNMAPPED_INERT)
    )
    assert mapped == set(config.INERT_DEFAULT_KEYS), (
        "a new inert key must be mapped into an init consent group (or UNMAPPED_INERT)"
    )
    # No key double-counted across groups.
    total = (
        len(wizard.GROUP_A_CHECKERS)
        + len(wizard.GROUP_B_VAULT)
        + len(wizard.GROUP_S_LAUNCH_CHECK)
        + len(wizard.GROUP_C)
        + len(wizard.UNMAPPED_INERT)
    )
    assert total == len(config.INERT_DEFAULT_KEYS)


def test_codex_debate_incremental_is_inert_and_not_asked() -> None:
    """tp#2992: the incremental-debate switch is inert and never a first-run question."""
    assert "codex_debate_incremental" in config.INERT_DEFAULT_KEYS
    assert "codex_debate_incremental" in wizard.UNMAPPED_INERT


# ------------------------------ non-TTY exit 3 ------------------------------ #
def test_non_tty_without_yes_or_minimal_exits_3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert wizard.run(_args()) == 3


# ------------------------------ -y writes the recommended profile ------------------------------ #
def test_yes_writes_checkers_on_no_vault(
    _claude_home: Path, _stub_installers: dict[str, int]
) -> None:
    assert wizard.run(_args(yes=True)) == 0
    data = _load(_claude_home)
    for key in wizard.GROUP_A_CHECKERS:
        assert data[key] is True
    # No vault → no vault features, no vault anchor, group C stays off (absent = default).
    for key in (*wizard.GROUP_B_VAULT, "copilot_usage", "resume_halted", "reap", "vault_root"):
        assert key not in data
    # Installers all ran (obsidian-setup skipped without a vault).
    assert _stub_installers["hooks"] and _stub_installers["commands"]
    assert "obsidian" not in _stub_installers


def test_yes_with_vault_enables_vault_features(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _claude_home: Path,
    _stub_installers: dict[str, int],
) -> None:
    # A resolvable credential scrubber is what unlocks the launch check (never probe
    # the developer's real PATH here — the answer would differ per machine).
    monkeypatch.setattr(wizard, "scrubber_status", lambda: ("/opt/stub/scrubber", ""))
    vault = tmp_path / "v"
    vault.mkdir()
    assert wizard.run(_args(yes=True, vault_root=str(vault))) == 0
    data = _load(_claude_home)
    for key in (*wizard.GROUP_B_VAULT, *wizard.GROUP_S_LAUNCH_CHECK):
        assert data[key] is True
    assert data["vault_root"] == str(vault)
    assert data["future_dir"] == f"{vault}/01-llm/ccc-tasks/future"
    assert _stub_installers.get("obsidian")


def test_yes_with_vault_but_no_scrubber_writes_no_mirror_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _claude_home: Path,
    _stub_installers: dict[str, int],
) -> None:
    """No scrubber → the FUTURE files go on, the launch check stays off; the retired
    mirror keys (tp#2266 B10) are never written."""
    monkeypatch.setattr(
        wizard,
        "scrubber_status",
        lambda: (None, "no scrubber configured (mirror_scrub_cmd is empty)"),
    )
    vault = tmp_path / "v"
    vault.mkdir()
    assert wizard.run(_args(yes=True, vault_root=str(vault))) == 0
    data = _load(_claude_home)
    assert data["future_files"] is True
    assert "launch_secret_check" not in data
    for key in ("mirror_running", "mirror_done", "mirror_sessions", "running_dir", "done_dir"):
        assert key not in data
    assert "sessions_dir" not in data


def test_a_refused_install_hooks_exits_1_and_the_rest_still_runs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _claude_home: Path,
    _stub_installers: dict[str, int],
) -> None:
    """`install-hooks` refuses next to a `ccc hook` forwarder (tp#222): say so, exit 1.

    The other installers are independent of the hook wiring, so they still run — but
    `ccc init` must not report success on a machine whose hooks were never wired.
    """

    def refuse(*_a, **_k) -> int:
        _stub_installers["hooks"] = _stub_installers.get("hooks", 0) + 1
        return 1

    monkeypatch.setattr(install, "install_hooks", refuse)

    assert wizard.run(_args(yes=True)) == 1

    assert "install-hooks refused" in capsys.readouterr().out
    assert _stub_installers["hooks"] == 1
    assert _stub_installers["statusline"] and _stub_installers["commands"]
    assert _stub_installers["shell"] and _stub_installers["doctor"]


# ------------------------------ -m minimal ------------------------------ #
def test_minimal_writes_no_feature_flags_and_runs_no_installers(
    _claude_home: Path, _stub_installers: dict[str, int]
) -> None:
    assert wizard.run(_args(minimal=True)) == 0
    data = _load(_claude_home)
    for key in (*wizard.GROUP_A_CHECKERS, *wizard.GROUP_B_VAULT, *wizard.GROUP_C):
        assert key not in data
    assert _stub_installers == {} or "doctor" in _stub_installers  # only doctor may run
    assert "hooks" not in _stub_installers


# ------------------------------ existing config: refuse / -f backup ------------------------ #
def test_refuses_existing_config_without_force(
    _claude_home: Path, _stub_installers: dict[str, int]
) -> None:
    path = config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("reap = true\n", encoding="utf-8")
    assert wizard.run(_args(yes=True)) == 1
    # Untouched.
    assert path.read_text(encoding="utf-8") == "reap = true\n"


def test_force_backs_up_existing_config(
    _claude_home: Path, _stub_installers: dict[str, int]
) -> None:
    path = config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("reap = true\n", encoding="utf-8")
    assert wizard.run(_args(yes=True, force=True)) == 0
    backups = list(path.parent.glob("config.toml.ccc-backup-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "reap = true\n"
    # The new config is the -y profile (checkers on), not the old content.
    assert _load(_claude_home)["grade_on_turn"] is True


# ------------------------------ pure profile → config ------------------------------ #
def test_minimal_config_text_only_diffs_from_defaults() -> None:
    text = wizard.minimal_config_text(wizard.Profile(checkers=True))
    assert "grade_on_turn = true" in text
    assert "reap" not in text  # already default false → not emitted
    assert "verify_subgoals_llm" not in text  # never turned on by init


def test_config_values_vault_features_write_only_the_future_keys() -> None:
    values = wizard.config_values(wizard.Profile(vault_root="/tmp/v", vault_features=True))
    for key in wizard.GROUP_B_FUTURE:
        assert values[key] is True
    assert not any(key.startswith("mirror_") for key in values)
    assert not {"running_dir", "done_dir", "sessions_dir"} & set(values)


# ------------------------------ launch credential check (tp#2266) ------------------------------ #
def test_yes_without_vault_arms_launch_check_only_with_a_scrubber(
    monkeypatch: pytest.MonkeyPatch,
    _claude_home: Path,
    _stub_installers: dict[str, int],
) -> None:
    """The launch check needs no vault, only a resolvable scrubber (else it refuses launches)."""
    assert wizard.run(_args(yes=True)) == 0
    assert "launch_secret_check" not in _load(_claude_home)  # no scrubber → stays inert

    monkeypatch.setattr(wizard, "scrubber_status", lambda: ("/opt/stub/scrubber", ""))
    assert wizard.run(_args(yes=True, force=True)) == 0
    data = _load(_claude_home)
    assert data["launch_secret_check"] is True
    for key in wizard.GROUP_B_VAULT:  # still no vault features
        assert key not in data


def test_config_values_launch_check_is_its_own_consent() -> None:
    assert "launch_secret_check" not in wizard.config_values(wizard.Profile(checkers=True))
    values = wizard.config_values(wizard.Profile(launch_check=True))
    assert values == {"launch_secret_check": True}
