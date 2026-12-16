"""Tests for the generated WatchPaths future-sync launchd agent plist.

Unlike the periodic ``ccc daemon`` agent, the future-sync agent is WatchPaths-triggered.
It is now generated from config by :func:`command_center.launchd.future_sync_plist` (label,
watch path, log path and binary all resolved at generation time) rather than shipped as a
static hand-authored file. These tests pin the generated plist's shape and the keys the
launchd wiring depends on.
"""

from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

import pytest
from futurestub import launchd_cfg

from command_center import config, launchd

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by parameter name


def _real_cfg(tmp_path: Path) -> config.Config:
    """A config whose label looks like the real one (the future-sync scheme tells apart)."""
    vault = tmp_path / "vault"
    return config.Config(
        launchd_label="com.test.claude-command-center",
        vault_root=str(vault),
        future_dir=str(vault / "01-llm" / "ccc-tasks" / "future"),
    )


_cfg = launchd_cfg


@pytest.fixture
def plist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    xml = launchd.future_sync_plist(_cfg(tmp_path))
    return plistlib.loads(xml.encode("utf-8"))


def test_plist_parses(plist: dict) -> None:
    assert isinstance(plist, dict)


def test_label_derives_from_config(plist: dict) -> None:
    # The future-sync label is the configured label's prefix + ".ccc-future-sync", the label
    # the installed agent uses (tp#769) — not "<launchd_label>-future-sync".
    assert plist["Label"] == "com.test.ccc-future-sync"
    assert launchd.future_sync_label(_real_cfg(Path("/tmp"))) == "com.test.ccc-future-sync"
    assert (
        launchd.future_sync_label(_real_cfg(Path("/tmp")))
        != "com.test.claude-command-center-future-sync"
    )


def test_program_arguments_run_sync_future(plist: dict) -> None:
    args = plist["ProgramArguments"]
    assert args[1] == "sync-future"
    assert args[0].endswith("ccc")


def test_watch_paths_covers_future_task_root(tmp_path: Path, plist: dict) -> None:
    # Watches the parent of future_dir — the vault's task-files root — so any
    # future/running/done edit triggers a sync.
    assert plist["WatchPaths"] == [str(tmp_path / "vault" / "01-llm" / "ccc-tasks")]


def test_throttle_interval_set(plist: dict) -> None:
    assert plist["ThrottleInterval"] == 10


def test_override_env_values_are_xml_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    # tp#409: a CCC_HOME/CLAUDE_HOME holding & or < must still yield a parseable plist.
    monkeypatch.setenv("CCC_HOME", "/x/a&b")
    monkeypatch.setenv("CLAUDE_HOME", "/y/<c>")
    for xml in (
        launchd.plist_content("/bin/ccc", 60, Path("/tmp/logs"), "com.test.ccc"),
        launchd.future_sync_plist_content("/bin/ccc", "com.test.fs", "/w", "/l.log"),
        launchd.quota_probe_plist_content("/bin/ccc", "com.test.qp", "/l.log"),
    ):
        env = plistlib.loads(xml.encode("utf-8"))["EnvironmentVariables"]
        assert env["CCC_HOME"] == "/x/a&b"
        assert env["CLAUDE_HOME"] == "/y/<c>"


def test_run_at_load_true(plist: dict) -> None:
    assert plist["RunAtLoad"] is True


def test_environment_guards_present(plist: dict) -> None:
    env = plist["EnvironmentVariables"]
    assert env["CCC_INTERNAL"] == "1"
    assert env["AI_NO_AUTOCOMMIT"] == "1"
    assert "PATH" in env and "HOME" in env


def test_log_paths_under_command_center_home(tmp_path: Path, plist: dict) -> None:
    app_home = str(tmp_path / "home" / "command-center")
    assert plist["StandardOutPath"].startswith(app_home)
    assert plist["StandardErrorPath"].startswith(app_home)
    assert plist["StandardOutPath"].endswith("future-sync.log")


def test_daemon_plist_label_derives_from_config(tmp_path: Path) -> None:
    # The periodic daemon agent's label is likewise config-driven.
    xml = launchd.plist_content("/x/ccc", 300, tmp_path, agent_label="com.test.ccc")
    data = plistlib.loads(xml.encode("utf-8"))
    assert data["Label"] == "com.test.ccc"
    assert data["ProgramArguments"] == ["/x/ccc", "daemon"]


# ------------------------- resident panel server agent (tp#70 S5a) ------------------------- #
@pytest.fixture
def panel_plist(tmp_path: Path) -> dict:
    xml = launchd.panel_server_plist_content(
        "/opt/it's ccc/bin/ccc",
        launchd.panel_server_label(_cfg(tmp_path)),
        tmp_path / "app home",
        {"CCC_HOME": "/x/<&>"},
    )
    return plistlib.loads(xml.encode("utf-8"))


def test_panel_server_label_derives_from_config(tmp_path: Path, panel_plist: dict) -> None:
    assert launchd.panel_server_label(_cfg(tmp_path)) == "com.test.ccc-panel-server"
    assert panel_plist["Label"] == "com.test.ccc-panel-server"
    assert launchd.panel_server_plist_path(_cfg(tmp_path)).name == "com.test.ccc-panel-server.plist"


def test_panel_server_plist_shape(tmp_path: Path, panel_plist: dict) -> None:
    assert panel_plist["ProgramArguments"] == ["/opt/it's ccc/bin/ccc", "panel-server"]
    assert panel_plist["KeepAlive"] == {"SuccessfulExit": False}
    assert panel_plist["RunAtLoad"] is True
    assert panel_plist["LimitLoadToSessionType"] == "Aqua"
    assert panel_plist["ProcessType"] == "Interactive"
    env = panel_plist["EnvironmentVariables"]
    assert env["PATH"] and env["HOME"] and env["CCC_HOME"] == "/x/<&>"  # escaped, round-trips
    assert panel_plist["StandardOutPath"] == str(tmp_path / "app home" / "panel-server.log")
    assert panel_plist["StandardErrorPath"] == str(tmp_path / "app home" / "panel-server.err")


class _Launchctl:
    """Records every ``launchctl`` call; ``loaded`` drives ``print``'s exit code."""

    def __init__(self, loaded: bool = False) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.loaded = loaded

    def __call__(self, *args: str):  # noqa: ANN204
        self.calls.append(args)
        rc = 0
        if args[0] == "print":
            rc = 0 if self.loaded else 113
        elif args[0] == "bootstrap":
            self.loaded = True
        elif args[0] == "bootout":
            self.loaded = False
        return subprocess.CompletedProcess(["launchctl", *args], rc, "", "")


@pytest.fixture
def fake_launchctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Launchctl:
    fake = _Launchctl()
    monkeypatch.setattr(launchd, "_launchctl", fake)
    monkeypatch.setattr(launchd.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(launchd.Path, "home", classmethod(lambda cls: tmp_path / "userhome"))
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude"))
    monkeypatch.delenv("CCC_HOME", raising=False)
    monkeypatch.setattr(launchd.config, "load_config", lambda: _cfg(tmp_path))
    monkeypatch.setattr(launchd, "_ccc_path", lambda: "/opt/ccc")
    return fake


def test_panel_server_install_writes_plist_poker_and_bootstraps(
    tmp_path: Path, fake_launchctl: _Launchctl
) -> None:
    assert launchd.panel_server_install() == 0
    plist = launchd.panel_server_plist_path()
    assert plist.exists()
    poker = tmp_path / "claude" / "command-center" / "panel-poke.sh"
    assert poker.exists() and "COLD_CCC=/opt/ccc" in poker.read_text()
    verbs = [call[0] for call in fake_launchctl.calls]
    assert "bootstrap" in verbs
    assert launchd.panel_server_loaded()


def test_panel_server_stop_start_uninstall_and_purge(
    tmp_path: Path, fake_launchctl: _Launchctl
) -> None:
    launchd.panel_server_install()
    assert launchd.panel_server_stop() == 0 and not fake_launchctl.loaded
    assert launchd.panel_server_start() == 0 and fake_launchctl.loaded
    poker = tmp_path / "claude" / "command-center" / "panel-poke.sh"
    assert launchd.panel_server_uninstall() == 0
    assert not launchd.panel_server_plist_path().exists()
    assert poker.exists()  # kept: Karabiner may still point at it
    launchd.panel_server_install()
    assert launchd.panel_server_uninstall(purge=True) == 0
    assert not poker.exists()


def test_panel_server_start_without_install_fails(fake_launchctl: _Launchctl) -> None:
    assert launchd.panel_server_start() == 1
    assert not any(call[0] == "bootstrap" for call in fake_launchctl.calls)


@pytest.mark.usefixtures("fake_launchctl")
def test_daemon_install_never_touches_the_panel_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opt-in contract: `ccc daemon --install` does not install the panel server."""
    monkeypatch.setattr(
        launchd.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", ""),
    )
    monkeypatch.setattr(launchd, "quota_probe_plist", lambda cfg=None: "<plist/>")
    launchd.install()
    assert not launchd.panel_server_plist_path().exists()
    assert not (tmp_path / "claude" / "command-center" / "panel-poke.sh").exists()


# ------------------- every interpolated value is XML-escaped (tp#421) ------------------- #
_NASTY = "/a&b/<c>/d"


def _builders(nasty: str) -> dict[str, dict]:
    """Each install-time builder fed *nasty* in every argument it interpolates."""
    return {
        "daemon": plistlib.loads(
            launchd.plist_content(nasty + "/ccc", 60, Path(nasty), "com.t" + nasty).encode()
        ),
        "future_sync": plistlib.loads(
            launchd.future_sync_plist_content(
                nasty + "/ccc", "l" + nasty, nasty + "/w", nasty + "/l.log"
            ).encode()
        ),
        "quota_probe": plistlib.loads(
            launchd.quota_probe_plist_content(
                nasty + "/ccc", "l" + nasty, nasty + "/l.log", nasty + "/ai"
            ).encode()
        ),
    }


def test_every_interpolated_value_round_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launchd.Path, "home", classmethod(lambda cls: Path("/h&<>")))
    monkeypatch.setattr(launchd, "_path_env", lambda: "/p&q:/<r>")
    monkeypatch.delenv("CCC_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    got = _builders(_NASTY)
    daemon, sync, probe = got["daemon"], got["future_sync"], got["quota_probe"]
    assert daemon["Label"] == "com.t" + _NASTY
    assert daemon["ProgramArguments"][0] == _NASTY + "/ccc"
    assert daemon["StandardOutPath"] == _NASTY + "/daemon.log"
    assert daemon["StandardErrorPath"] == _NASTY + "/daemon.err"
    assert sync["Label"] == "l" + _NASTY
    assert sync["WatchPaths"] == [_NASTY + "/w"]
    assert sync["StandardOutPath"] == sync["StandardErrorPath"] == _NASTY + "/l.log"
    assert probe["Label"] == "l" + _NASTY
    assert probe["ProgramArguments"][0] == _NASTY + "/ccc"
    assert probe["EnvironmentVariables"]["AI_BIN"] == _NASTY + "/ai"
    assert probe["StandardOutPath"] == probe["StandardErrorPath"] == _NASTY + "/l.log"
    for data in got.values():
        assert data["EnvironmentVariables"]["HOME"] == "/h&<>"
        assert data["EnvironmentVariables"]["PATH"] == "/p&q:/<r>"


def test_builder_parity_with_plain_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pins key set and value types of each builder (strings stay strings, bools bools)."""
    monkeypatch.setattr(launchd.Path, "home", classmethod(lambda cls: Path("/h")))
    monkeypatch.setattr(launchd, "_path_env", lambda: "/p")
    monkeypatch.delenv("CCC_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    base_env = {"PATH": "/p", "HOME": "/h"}
    guards = {"CCC_INTERNAL": "1", "AI_NO_AUTOCOMMIT": "1"}
    daemon = plistlib.loads(launchd.plist_content("/c", 300, Path("/l"), "com.d").encode())
    assert daemon == {
        "Label": "com.d",
        "ProgramArguments": ["/c", "daemon"],
        "EnvironmentVariables": base_env,
        "StartInterval": 300,
        "RunAtLoad": True,
        "StandardOutPath": "/l/daemon.log",
        "StandardErrorPath": "/l/daemon.err",
    }
    sync = plistlib.loads(launchd.future_sync_plist_content("/c", "fs", "/w", "/l").encode())
    assert sync == {
        "Label": "fs",
        "ProgramArguments": ["/c", "sync-future"],
        "WatchPaths": ["/w"],
        "ThrottleInterval": 10,
        "RunAtLoad": True,
        "EnvironmentVariables": {**guards, **base_env},
        "StandardOutPath": "/l",
        "StandardErrorPath": "/l",
    }
    probe = plistlib.loads(launchd.quota_probe_plist_content("/c", "qp", "/l").encode())
    assert probe == {
        "Label": "qp",
        "ProgramArguments": ["/c", "quota", "-P"],
        "EnvironmentVariables": {**guards, **base_env},
        "StartInterval": launchd.QUOTA_PROBE_INTERVAL_SEC,
        "RunAtLoad": False,
        "StandardOutPath": "/l",
        "StandardErrorPath": "/l",
    }
    with_ai = plistlib.loads(launchd.quota_probe_plist_content("/c", "qp", "/l", "/ai").encode())
    assert with_ai["EnvironmentVariables"] == {**guards, **base_env, "AI_BIN": "/ai"}


def test_print_plist_renders_every_installed_agent_without_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    cfg = _real_cfg(tmp_path)
    monkeypatch.setattr(launchd.config, "load_config", lambda: cfg)
    monkeypatch.setattr(launchd, "_plist_path", lambda *_: tmp_path / "never-written.plist")

    def no_launchctl(*_a: object, **_k: object) -> None:
        raise AssertionError("print must not call launchctl")

    monkeypatch.setattr(launchd.subprocess, "run", no_launchctl)
    rendered = launchd.plists(cfg)
    assert set(rendered) == {
        "com.test.claude-command-center",
        "com.test.claude-command-center.await",
        "com.test.ccc-quota-probe",
        "com.test.ccc-future-sync",
        "com.test.ccc-tab-watch",
    }
    for agent_label, xml in rendered.items():
        assert launchd.print_plist(agent_label) == 0
        out = capsys.readouterr().out
        assert out == xml
        assert plistlib.loads(out.encode("utf-8"))["Label"] == agent_label
    assert launchd.print_plist("com.test.nope") == 2
    assert not (tmp_path / "never-written.plist").exists()


def test_install_and_uninstall_cover_the_future_sync_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    cfg = _real_cfg(tmp_path)
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setattr(launchd.config, "load_config", lambda: cfg)
    monkeypatch.setattr(
        launchd, "_plist_path", lambda name=None: agents / f"{name or cfg.launchd_label}.plist"
    )
    monkeypatch.setattr(
        launchd.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", ""),
    )
    assert launchd.install() == 0
    assert (agents / "com.test.ccc-future-sync.plist").exists()
    assert (agents / "com.test.ccc-tab-watch.plist").exists()
    assert len(list(agents.glob("*.plist"))) == 5
    assert launchd.uninstall() == 0
    assert not list(agents.glob("*.plist"))


def test_external_labels_are_never_written_or_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`launchd_external_labels`: install/uninstall skip them, install-update-window refuses."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    cfg = _real_cfg(tmp_path)
    cfg.launchd_external_labels = [
        launchd.label(cfg),
        launchd.await_poller_label(cfg),
        launchd.quota_probe_label(cfg),
        launchd.future_sync_label(cfg),
        launchd.update_window_label(cfg),
    ]
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    owned = agents / f"{launchd.label(cfg)}.plist"
    owned.write_text("<plist/>", encoding="utf-8")
    monkeypatch.setattr(launchd.config, "load_config", lambda: cfg)
    monkeypatch.setattr(
        launchd, "_plist_path", lambda name=None: agents / f"{name or cfg.launchd_label}.plist"
    )
    calls: list[list[str]] = []

    def run(*a, **_k):  # noqa: ANN002, ANN003, ANN202
        calls.append(a[0])
        return subprocess.CompletedProcess(a[0], 0, "", "")

    monkeypatch.setattr(launchd.subprocess, "run", run)
    assert launchd.install() == 0
    assert sorted(p.name for p in agents.glob("*.plist")) == sorted(
        [owned.name, f"{launchd.tab_watch_label(cfg)}.plist"]
    )
    assert owned.read_text(encoding="utf-8") == "<plist/>"  # untouched
    assert launchd.uninstall() == 0
    assert [p.name for p in agents.glob("*.plist")] == [owned.name]
    assert not any(str(owned) in call for call in calls)
    assert launchd.update_window_install(cfg) == 2
    assert launchd.update_window_install(cfg, remove=True) == 2
    assert not launchd.update_window_plist_path(cfg).exists()


def test_tab_watch_plist_runs_resident_watcher(tmp_path: Path) -> None:
    cfg = _real_cfg(tmp_path)
    plist = plistlib.loads(launchd.tab_watch_plist(cfg).encode("utf-8"))
    assert plist["Label"] == "com.test.ccc-tab-watch"
    assert plist["ProgramArguments"][1:] == ["tab-symbol", "--watch"]
    assert plist["KeepAlive"] is True
    assert plist["RunAtLoad"] is True
    assert plist["EnvironmentVariables"]["AI_NO_AUTOCOMMIT"] == "1"
    assert launchd.tab_watch_label(cfg) in launchd.plists(cfg)
