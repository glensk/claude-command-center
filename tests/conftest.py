"""Shared test fixtures — hermetic isolation from the real machine.

The per-tab badge system (:mod:`command_center.tabsymbol`) is filesystem-backed:
``assign``/``read`` persist one small file per iTerm tab under
``~/.cache/iterm-tab-symbol`` (overridable via ``CCC_TAB_SYMBOL_DIR``), and the
hook / daemon / TUI paths push ``"<badge> <leaf>"`` to the *live* iTerm tab whose
``$ITERM_SESSION_ID`` they read from the environment.

Without isolation a test run leaks into the developer's real session:

* ``tabsymbol.assign`` writes into the real cache, claiming a real palette slot.
  With the palette near capacity this forces a reclaim of a real tab's badge,
  reshuffling the cache so live tab **titles** (set on the last ``cd``/seed) no
  longer match the row the command center shows — the exact "tab symbols disagree"
  bug.
* the SessionStart hook reads the *tester's own* ``$ITERM_SESSION_ID`` and pushes
  a ``"<badge> repo"`` title onto the real tab the suite is running in.

This autouse fixture redirects the cache to a throwaway dir and unsets
``ITERM_SESSION_ID`` for every test, so the suite can neither pollute the real
badge cache nor drive real iTerm tabs. Tests that exercise the badge code on
purpose (``test_tabsymbol``, ``test_tui``) still point the cache at their own
``tmp_path`` — that simply re-overrides this default, which is fine.
"""

# pylint: disable=too-many-lines  # the suite-wide isolation fixtures live in this one file
from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import pytest
import websockets.legacy.client
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import ServerConnection, serve

# The iTerm Python API guard (tp#1793 B2) stubs this package's shared Connection class.
_iterm2: types.ModuleType | None
try:
    _iterm2 = importlib.import_module("iterm2")
except ImportError:  # pragma: no cover - iterm2 is a hard dependency of ccc
    _iterm2 = None


def pytest_configure(config: pytest.Config) -> None:
    """Register the tests-only opt-out markers of the real-machine guards below (tp#1793)."""
    for line in (
        "real_signal: opt OUT of the os.kill / os.killpg guard and the tmux/kill/ccc Popen guard",
        "real_osascript: opt OUT of the osascript Popen guard (see _guard_real_spawns)",
        "real_iterm: opt OUT of the iTerm Python API guard (see _guard_real_iterm_api)",
        "real_title_writer: keep the real terminal.set_session_titles* (Popen guard stays on)",
    ):
        config.addinivalue_line("markers", line)


@pytest.fixture(autouse=True)
def _no_job_outcome_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop an inherited ``JOB_OUTCOME_FILE``: a suite run by a job wrapper must not let the
    tests' ``ccc daemon`` / ``sync-future`` calls overwrite the wrapper's own outcome."""
    monkeypatch.delenv("JOB_OUTCOME_FILE", raising=False)


@pytest.fixture(autouse=True)
def _isolate_home(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin ``$HOME`` AND ``Path.home()`` under ``tmp_path`` for every test.

    ``CLAUDE_HOME`` / ``CODEX_HOME`` were already pinned below, but the Codex SEAT
    registry does not read either: ``quota._canonical_codex_homes`` calls ``Path.home()``
    directly and hard-codes ``$HOME/.codex`` as the ``default`` seat. So on any machine
    with real Codex logins the seat ranking under test silently included the developer's
    own seats — the tp#212 failure exactly: two pin tests ranked the real ``~/.codex``
    ahead of their fixture pin and failed on that machine only.

    ``CCC_HOME`` is pinned too, so ``config.app_home()`` (the cooldown store, the seat
    attempt ledger) never lands in the real tree. The config memo and the per-home Codex
    caches are dropped, because both are keyed on paths this fixture has just moved.

    Opt out with ``@pytest.mark.real_home`` — ONLY for a test that genuinely cannot be
    made hermetic.
    """
    if request.node.get_closest_marker("real_home"):
        return
    # Deliberately NOT ``tmp_path / "home"``: several tests build their own fake ``home``
    # dir there and would collide with this one.
    home = tmp_path / "_isolated_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CCC_HOME", str(tmp_path / "ccc-home"))
    # Resolved from ``$HOME`` on every call, not frozen: a test that re-points ``$HOME``
    # itself (``three_seats``, the ``resolve_workdir`` guards) must still be believed.
    monkeypatch.setattr(
        Path, "home", classmethod(lambda _cls: Path(os.environ.get("HOME") or home))
    )
    from command_center import config as _config  # pylint: disable=import-outside-toplevel
    from command_center import usage as _usage  # pylint: disable=import-outside-toplevel

    _config.invalidate_config_cache()
    _usage._codex_cache.clear()  # noqa: SLF001
    _usage._codex_email_cache.clear()  # noqa: SLF001


def _under_tmp(path: Path, roots: tuple[Path, ...]) -> bool:
    """True when *path* lives under one of the throwaway *roots*."""
    try:
        resolved = path.expanduser().resolve()
    except OSError:  # pragma: no cover - resolve() fails only on exotic filesystems
        resolved = Path(str(path))
    return any(resolved == root or root in resolved.parents for root in roots)


@pytest.fixture(autouse=True)
def _guard_real_codex_reads(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail loudly when a test reads a Codex home outside the throwaway roots.

    :func:`_isolate_home` prevents the leak; this proves it. Every reader that touches a
    ``CODEX_HOME`` (rollout files, ``auth.json``, the live usage cache) is wrapped, so a
    future refactor that reintroduces a bare ``Path.home()/".codex"`` read fails a test
    instead of quietly re-reading the developer's real credentials.
    """
    if request.node.get_closest_marker("real_home"):
        return
    from command_center import codex_in_claude as _cic  # pylint: disable=import-outside-toplevel
    from command_center import usage as _usage  # pylint: disable=import-outside-toplevel

    roots = (
        tmp_path_factory.getbasetemp().resolve(),
        Path("/private/tmp").resolve(),
        Path("/tmp").resolve(),  # noqa: S108  # the pytest basetemp itself lives here
    )

    def _wrap(module: object, name: str, home_arg: int) -> None:
        original = getattr(module, name)

        def guarded(*args: object, **kwargs: object) -> object:
            home = kwargs.get("home")
            if home is None and len(args) > home_arg:
                home = args[home_arg]
            if isinstance(home, Path) and not _under_tmp(home, roots):
                raise AssertionError(f"test read a Codex home outside tmp: {home}")
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, guarded)

    _wrap(_usage, "read_codex_usage", 1)
    _wrap(_usage, "read_codex_live", 0)
    _wrap(_usage, "codex_account_email", 0)
    _wrap(_cic, "_codex_rate_snapshot", 0)


# --------------------------------------------------------------------------- #
# Kill guard, Popen guard and out-of-tmp audit file (tp#1793)
#
# The guard logic lives in ONE tests-only module, ``tests/_childguard/ccc_test_guard.py``:
# this conftest installs it per test (B1/B2, through monkeypatch), and
# ``tests/_childguard/sitecustomize.py`` installs it in every Python child of the suite
# (B3; see :func:`_pin_child_guard_env`). Its real ``os.kill`` / ``Popen`` references are
# captured at import, before any test can patch them.
# --------------------------------------------------------------------------- #
_CHILDGUARD_DIR = Path(__file__).resolve().parent / "_childguard"
if str(_CHILDGUARD_DIR) not in sys.path:
    sys.path.append(str(_CHILDGUARD_DIR))
import ccc_test_guard as guard  # noqa: E402  # pylint: disable=wrong-import-position

# The developer's REAL home, captured at guard import — before ``_isolate_home``
# re-points ``$HOME`` / ``Path.home()`` for the first test.
_REAL_HOME = guard._REAL_HOME
_AUDIT_CHANNELS = guard._AUDIT_CHANNELS  # B2's conftest-only channels are appended below
_AUDIT_CHANNELS.append("spawn_ccc")
_AUDIT_CHANNELS.append("iterm_api:snapshot._connect")
if _iterm2 is not None:
    _AUDIT_CHANNELS.append("iterm_api:Connection.async_create")


@pytest.fixture(scope="session", autouse=True)
def _kill_audit_header() -> None:
    """Write this session's header (the instrumented channels) to the audit file up front."""
    guard._audit_write({})


@pytest.fixture(autouse=True)
def _guard_real_signals(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Route every ``os.kill`` / ``os.killpg`` through ``guard._guarded_signal`` (tp#1793).

    Tests that fake ``os.kill`` themselves simply re-override this (monkeypatch is
    last-wins). Every ``closelog.log_close`` call is mirrored into the audit file too,
    then the original still writes the tmp events.log, and every ``subprocess.Popen``
    child pid is remembered (``guard._OWN_PIDS``). Opt out of the signal guard (not the
    mirror or the pid record) with ``@pytest.mark.real_signal``.
    """
    nodeid = request.node.nodeid
    from command_center import closelog  # pylint: disable=import-outside-toplevel

    original_log_close = closelog.log_close

    def mirrored_log_close(
        session_id: str, pid: int, path: str, *, note: str = "", who: str = ""
    ) -> None:
        guard._audit_write(
            guard._audit_record(
                nodeid,
                "log_close",
                pid,
                None,
                "log_close",
                session_id=session_id,
                path=path,
                note=note,
                who=who,
            )
        )
        original_log_close(session_id, pid, path, note=note, who=who)

    monkeypatch.setattr(closelog, "log_close", mirrored_log_close)
    monkeypatch.setattr(subprocess.Popen, "_execute_child", guard._record_popen_child)
    if request.node.get_closest_marker("real_signal"):
        return

    def guarded_kill(pid: int, sig: int, /) -> None:
        guard._guarded_signal(nodeid, "os.kill", pid, sig)

    def guarded_killpg(pgid: int, sig: int, /) -> None:
        guard._guarded_signal(nodeid, "os.killpg", pgid, sig)

    monkeypatch.setattr(os, "kill", guarded_kill)
    monkeypatch.setattr(os, "killpg", guarded_killpg)


@pytest.fixture(autouse=True)
def _pin_child_guard_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Arm the subprocess-child guard (tp#1793 B3) in every Python child a test starts.

    ``tests/_childguard`` goes first on ``PYTHONPATH``, so a child's ``site`` imports its
    ``sitecustomize``; ``CCC_TEST_KILL_AUDIT`` (resolved now: the env value or the real-home
    default) activates it and ``CCC_TEST_ROOT_PID`` names the pytest pid as the descendant
    root. A test that builds its child env from ``os.environ`` keeps all three; one that
    REPLACES ``PYTHONPATH`` runs its children unguarded.
    """
    monkeypatch.setenv(guard._AUDIT_ENV, str(guard._audit_path()))
    monkeypatch.setenv(guard._ROOT_ENV, str(guard._State.root_pid))
    existing = [entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry]
    if str(_CHILDGUARD_DIR) not in existing:
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(_CHILDGUARD_DIR), *existing]))


# --------------------------------------------------------------------------- #
# Popen, spawn_ccc and iTerm Python API guards (tp#1793 B2)
#
# The other ways a test reaches the real machine: an ``osascript`` that drives iTerm
# (close a tab, type into one), a ``tmux kill-pane`` / ``kill`` binary, the live installed
# ``ccc`` (``spawn.spawn_ccc``), and the iTerm Python API (``async_send_text`` into a real
# tab). Each refusal writes a ``refused`` audit line, then raises ``AssertionError``.
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _guard_real_spawns(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse a real ``osascript`` / ``tmux`` / ``kill`` / ``ccc`` exec and ``spawn_ccc``.

    The guard sits in ``Popen._execute_child``, under every ``subprocess.run`` /
    ``check_output`` / ``Popen`` (also one built from a captured ``Popen`` reference), so a
    test that fakes the caller (``subprocess.run``, ``terminal._osascript``, ...) never
    reaches it, and one that does reach it would really have started the binary. The child
    pid record of :func:`_guard_real_signals` still runs for everything let through.
    Opt-outs: ``@pytest.mark.real_osascript`` (osascript), ``@pytest.mark.real_signal``
    (tmux, kill, ccc). ``spawn.spawn_ccc`` is stubbed outright; a test that drives it
    patches its own fake over this one (monkeypatch is last-wins).
    """
    request.getfixturevalue("_guard_real_signals")  # its _execute_child first, ours on top
    nodeid = request.node.nodeid
    basetemp = tmp_path_factory.getbasetemp().resolve()
    opted_out = frozenset(
        name
        for name, marker in guard._POPEN_GUARDED.items()
        if request.node.get_closest_marker(marker)
    )

    def guarded_execute_child(
        self: subprocess.Popen, args: object, executable: object, *rest: object, **kwargs: object
    ) -> None:
        guard._popen_check(nodeid, (args, executable, rest, kwargs), basetemp, opted_out)
        guard._record_popen_child(self, args, executable, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "_execute_child", guarded_execute_child)

    from command_center import spawn  # pylint: disable=import-outside-toplevel

    def refused_spawn_ccc(args: list[str], *, internal: bool = True) -> NoReturn:
        guard._audit_write(
            guard._refusal(nodeid, "spawn_ccc", target="ccc", argv=list(args)[: guard._ARGV_KEEP])
        )
        raise AssertionError(
            f"a test reached the real spawn.spawn_ccc({args!r}, internal={internal}); "
            "monkeypatch spawn.spawn_ccc"
        )

    monkeypatch.setattr(spawn, "spawn_ccc", refused_spawn_ccc)


@pytest.fixture(autouse=True)
def _guard_real_iterm_api(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse the iTerm Python API: ``snapshot._connect`` and ``iterm2.Connection.async_create``.

    ``terminal`` connects through ``iterm_conn.open_connection`` and ``iterm_api.ItermLink``
    inline, so the shared ``iterm2.Connection.async_create`` is stubbed.
    Tests that fake iTerm (their own ``sys.modules["iterm2"]``, their own
    ``async_create`` or ``snapshot._connect``) re-override this. Opt out with
    ``@pytest.mark.real_iterm``.
    """
    if request.node.get_closest_marker("real_iterm"):
        return
    nodeid = request.node.nodeid
    from command_center import snapshot  # pylint: disable=import-outside-toplevel

    def refused_connect(*_args: object, **_kwargs: object) -> NoReturn:
        guard._audit_write(guard._refusal(nodeid, "iterm_api:snapshot._connect", target="iTerm2"))
        raise AssertionError("a test reached the real iTerm Python API via snapshot._connect")

    monkeypatch.setattr(snapshot, "_connect", refused_connect)
    if _iterm2 is None:  # pragma: no cover - iterm2 is a hard dependency of ccc
        return

    def refused_async_create(*_args: object, **_kwargs: object) -> NoReturn:
        guard._audit_write(
            guard._refusal(nodeid, "iterm_api:Connection.async_create", target="iTerm2")
        )
        raise AssertionError("a test reached the real iTerm Python API (Connection.async_create)")

    monkeypatch.setattr(_iterm2.Connection, "async_create", staticmethod(refused_async_create))


@pytest.fixture(autouse=True)
def _guard_real_trust_writes(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail loudly when a test would trust a folder in a REAL account's ``.claude.json``.

    ``accounts.ensure_trusted`` writes ``projects[<cwd>].hasTrustDialogAccepted`` into the
    billing account's ``.claude.json``. Between its introduction (2026-09-01) and the
    ``$HOME`` pin in :func:`_isolate_home` (2026-09-09) a ``~/.claude-work`` account
    resolved against the real home, and the live cwork file collected ``/repo/new``,
    ``/repo/x`` and temp-repo entries (tp#442). This proves the pin keeps holding —
    also for ``@pytest.mark.real_home`` tests, which must never write trust either.
    """
    from command_center import accounts as _accounts  # pylint: disable=import-outside-toplevel

    basetemp = tmp_path_factory.getbasetemp().resolve()
    original = _accounts.ensure_trusted

    def guarded(config_dir: str, cwd: str | Path | None = None) -> bool:
        target = _accounts._claude_json_path(config_dir).resolve()  # noqa: SLF001
        if _REAL_HOME in target.parents and basetemp not in target.parents:
            raise AssertionError(f"test would write trust into the real {target} (cwd={cwd})")
        return original(config_dir, cwd)

    monkeypatch.setattr(_accounts, "ensure_trusted", guarded)


@pytest.fixture(autouse=True)
def _seed_default_claude_json(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """Seed ``{}`` into the pinned default account's ``$HOME/.claude.json`` (tp#1512).

    ``ccc start-job`` refuses to launch into a folder the account does not trust, and
    ``ensure_trusted`` writes nothing for an account with no ``.claude.json`` — so
    without this every start-job test would hit the new refusal. Requests
    ``_isolate_home`` first so ``Path.home()`` is already under tmp; a
    ``@pytest.mark.real_home`` test is never seeded.
    """
    if request.node.get_closest_marker("real_home"):
        return
    request.getfixturevalue("_isolate_home")
    home = Path.home()
    if tmp_path.resolve() not in home.resolve().parents:
        return  # never seed outside this test's tmp dir
    seed = home / ".claude.json"
    if not seed.exists():
        seed.write_text("{}\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _stub_agents_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never spawn the real ``claude agents --json`` from a prune pass (empty roster)."""
    from command_center.adapters import claude_agents

    monkeypatch.setattr(claude_agents, "list_account_agents", lambda: [])


@pytest.fixture(autouse=True)
def _stub_reboot_reservation_tp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never run the real ``tp handoff -R`` (tp#3247 B5i): tp's store is not under the
    test's ``$HOME``. The default runner reports tp missing; a test injects its own
    ``Reservations(runner=…)`` (``tests/tpfake.py``)."""
    from command_center import reboot_reservations

    def _no_tp(argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
        del argv, timeout, lock_fd
        raise FileNotFoundError("tp is stubbed out in the test suite")

    monkeypatch.setattr(reboot_reservations, "spawn_tp", _no_tp)


@pytest.fixture(autouse=True)
def _stub_channel_probe(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let a test probe the developer's real iTerm2 for delivery-channel health.

    ``ccc await -r`` passes and ``ccc doctor`` call ``terminal.delivery_channel_health``
    (a Python-API connect + an AppleScript version query). Stubbed suite-wide to "both
    down, never connected"; a test of the probe itself opts out with
    ``@pytest.mark.real_channel_probe`` and stubs the rungs underneath instead.
    """
    if request.node.get_closest_marker("real_channel_probe"):
        return
    from command_center import terminal

    monkeypatch.setattr(
        terminal,
        "delivery_channel_health",
        lambda: {
            "python_api": False,
            "applescript": False,
            "checked_at": int(time.time()),
            "python_api_error": "stubbed in tests",
        },
    )


@pytest.fixture(autouse=True)
def _restore_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the process cwd back after every test.

    ``resume`` / ``start-job`` / ``fire-attached`` ``os.chdir`` into the session's cwd
    before their (mocked) exec, so a test driving them in-process used to leave the whole
    rest of the run in ``/tmp`` or a stale ``tmp_path`` — and ``test_smoke_matrix``'s
    ``uv venv`` then resolved its interpreter from there (tp#687).
    ``monkeypatch.chdir`` records the current cwd and restores it at teardown.
    """
    monkeypatch.chdir(os.getcwd())


# Ambient variables a live Claude Code session (or a codex-in-claude run) exports into
# the shell that runs pytest. ``CLAUDE_HOME`` is excluded: ``_pin_claude_home`` owns it.
_AMBIENT_ENV_PREFIXES = ("CLAUDE_", "CODEX_IN_CLAUDE_")
_AMBIENT_ENV_EXACT = frozenset({"CLAUDECODE"})
_AMBIENT_ENV_KEEP = frozenset({"CLAUDE_HOME"})


def _is_ambient_claude_env(key: str) -> bool:
    if key in _AMBIENT_ENV_KEEP:
        return False
    return key in _AMBIENT_ENV_EXACT or key.startswith(_AMBIENT_ENV_PREFIXES)


@pytest.fixture(autouse=True)
def _scrub_ambient_claude_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset every ``CLAUDE_*`` / ``CODEX_IN_CLAUDE_*`` / ``CLAUDECODE`` variable per test.

    The suite is routinely run from inside a Claude Code session, which exports
    ``CLAUDE_PID``, ``CLAUDE_CODE_SESSION_ID``, ``CLAUDE_SESSION_AIM`` and friends; ccc
    code reads those (``hooks.py`` resolves the live pid from ``CLAUDE_PID``). tp#225
    caught a test acting on the real session's pid that way and pinned just that one
    variable. tp#233 replaces the per-variable whack-a-mole with a prefix scrub, so a
    variable ccc starts reading tomorrow is isolated too. Tests that need one of these
    still ``setenv`` it (monkeypatch is last-wins), and subprocesses that copy
    ``os.environ`` inherit the scrubbed env.
    """
    for key in list(os.environ):
        if _is_ambient_claude_env(key):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _pin_claude_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin ``CLAUDE_HOME`` under ``tmp_path`` so NO test can touch the real ``~/.claude``.

    ``CLAUDE_HOME`` anchors everything ccc reads and writes: the SQLite store
    (``db_path``), the usage caches, and — critically — the user config
    (``config_path`` → ``~/.claude/command-center/config.toml``). Any test that reached
    ``config.load_config()`` / ``config.save_config()`` without setting ``CLAUDE_HOME``
    itself would read AND potentially overwrite the developer's REAL config. That is not
    hypothetical: the real ``config.toml`` was once silently wiped to defaults by a
    reload-modify-save path (a failed parse fell back to DEFAULTS, which a subsequent
    ``save_config`` then persisted). Individual tests already pin ``CLAUDE_HOME`` per the
    module convention, but a single one that forgot was enough to clobber the real home.

    Making the pin autouse closes that hole globally: every test defaults to a throwaway
    ``tmp_path/claude-home``. Tests that set ``CLAUDE_HOME`` themselves simply re-override
    this default (monkeypatch is last-wins within a test), so the existing per-test pins
    keep working unchanged.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))


@pytest.fixture(autouse=True)
def _pin_codex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin ``CODEX_HOME`` under ``tmp_path`` so NO test can read the real ``~/.codex``.

    ``config.codex_home()`` anchors the Codex usage sources: the session rollout files
    AND — since the live usage endpoint landed — ``auth.json``, which holds a real
    ChatGPT OAuth token. A test that reaches the Codex card (the TUI renders it on every
    tick, and its border title decodes the account e-mail out of that file) would
    otherwise read the developer's actual credential store. Pinning it to a throwaway
    dir keeps the suite hermetic; tests that need Codex data set ``CODEX_HOME``
    themselves and simply re-override this default (monkeypatch is last-wins).
    """
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))


@pytest.fixture(autouse=True)
def _isolate_relay_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the real context-relay state dir (relaunch records, retired
    markers); the dir is NOT created, so the retired marker stays inert unless a test
    makes it."""
    monkeypatch.setenv("CC_RELAY_STATE_DIR", str(tmp_path / "cc-relay-state"))
    monkeypatch.setenv("CC_RELAY_CAPSULE_DIR", str(tmp_path / "cc-relay-capsules"))


@pytest.fixture(autouse=True)
def _isolate_tab_symbol_side_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the real badge and tab colour caches and the real iTerm session.

    The colour cache dir is NOT created; setting ``CCC_TAB_RGB_DIR`` also makes
    ``tabcolor`` skip its tty repaints (sandboxed), the desired test behaviour.
    """
    monkeypatch.setenv("CCC_TAB_SYMBOL_DIR", str(tmp_path / "iterm-tab-symbol"))
    monkeypatch.setenv("CCC_TAB_RGB_DIR", str(tmp_path / "iterm-tab-rgb"))
    monkeypatch.setenv("CCC_ROLE_MARK_DIR", str(tmp_path / "ccc-role-mark"))
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    monkeypatch.delenv("TERM_OPEN_ID", raising=False)  # a term-open tab's id (tp#3467 B6)


@pytest.fixture(autouse=True)
def _isolate_session_title_writers(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No-op ``terminal.set_session_titles`` / ``set_session_titles_preserving`` (tp#1793).

    Both fire a detached ``osascript`` that walks every real iTerm session and renames
    the matching ones; the TUI and hook tests reached them unfaked until the B2 Popen
    guard refused it. Tests that patch their own fake simply re-override this
    (monkeypatch is last-wins); tests of the writers themselves opt out with
    ``@pytest.mark.real_title_writer`` and fake ``Popen`` — the Popen guard stays active.
    """
    if request.node.get_closest_marker("real_title_writer"):
        return
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    def _no_titles(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(terminal, "set_session_titles", _no_titles)
    monkeypatch.setattr(terminal, "set_session_titles_preserving", _no_titles)


@pytest.fixture(autouse=True)
def _isolate_relay_source_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``continue_session.launch_policy`` (tp#3396 B4) off the real machine.

    It lists the real tmux panes and walks the real ``ps`` ancestry of the source PID; a
    fixture PID (4242) may be a real process under a real GUI terminal. Every test sees no
    tmux pane and no GUI app, so a relay keeps its pre-B4 route; tests of the policy patch
    their own fakes over these (monkeypatch is last-wins). A tmux landing spawns the push
    hook (``codex_login.push_hook()``): an ambient ``CCC_PUSH_HOOK`` is dropped, so only a
    test's own hook ever runs (``$HOME`` is pinned, so the default hook is absent).
    """
    from command_center import codex_login, terminal  # pylint: disable=import-outside-toplevel

    monkeypatch.delenv(codex_login.PUSH_HOOK_ENV, raising=False)
    monkeypatch.setattr(terminal, "tmux_pane_ttys", frozenset)
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", lambda *_a: "")
    # The hook's terminal registry stamp (tp#3467 B6) probes the real ``ps`` for a
    # ``$CLAUDE_PID`` a test sets; registry tests patch their own fake over this.
    monkeypatch.setattr(terminal, "terminal_identity", lambda *_a: None)


@pytest.fixture(autouse=True)
def _isolate_bridge_from_iterm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the voice-bridge commands and the tab-title writer off the real iTerm.

    ``tab_titles.read_panes`` lists iTerm over osascript and ``set_titles_cas`` writes
    titles; ``bridge_target.default_deps`` would type into a real tab. Every test gets
    an unreadable iTerm, a no-op title writer and bridge deps whose machine seams refuse;
    tests that drive them patch their own fakes over these (monkeypatch is last-wins).
    """
    # pylint: disable=import-outside-toplevel
    from command_center import bridge_target, tab_titles

    def _no_iterm(*_args: object, **_kwargs: object) -> None:
        return None

    def _refuse(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("a test reached the real iTerm through the voice bridge")

    monkeypatch.setattr(tab_titles, "read_panes", _no_iterm)
    monkeypatch.setattr(tab_titles, "set_titles_cas", _no_iterm)
    monkeypatch.setattr(
        bridge_target,
        "default_deps",
        lambda: bridge_target.BridgeDeps(
            tab_vars=_refuse,
            panes=_refuse,
            send_text=_refuse,
            send_keys=_refuse,
            iterm_frontmost=_refuse,
            keystroke_idle=_refuse,
            focused_tab=_refuse,
            screen=_refuse,
        ),
    )


@pytest.fixture(autouse=True)
def _isolate_claude_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the real ``claude agents --json`` (both accounts' rosters).

    ``ccc sessions`` and the bridge's background-job refusal ask the real ``claude``
    binary per account. Every test sees an empty roster instead; tests of the roster
    pass their own ``runner`` / ``agents_reader`` (monkeypatch is last-wins).
    """
    from command_center.adapters import claude_agents  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(claude_agents, "_run_one", lambda *_a, **_k: "[]")


@pytest.fixture(autouse=True)
def _isolate_peek_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the real iTerm focus probe (peek's ccc-TUI-row fallback).

    ``peek.resolve_peek`` now checks whether the focused tab is the live ccc TUI
    (an AppleScript tty probe) BEFORE the uuid map. On a dev machine with a real
    TUI running that would fire osascript per test; pin the probe to ``None`` —
    tests that exercise the fallback re-patch ``peek._focused_tty`` themselves.
    """
    from command_center import peek as _peek  # pylint: disable=import-outside-toplevel
    from command_center import termfocus as _termfocus  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(_peek, "_focused_tty", lambda: None)
    # The frontmost terminal is iTerm2 unless a test says otherwise (the uuid rung the
    # older peek/park tests drive), and the TUI's own tab is unknown: no test reads the
    # real `lsappinfo` or focuses the developer's real terminal tab (tp#3467 B7).
    monkeypatch.setattr(_peek, "frontmost_app", lambda: "iterm")
    monkeypatch.setattr(_termfocus, "own_terminal", lambda: ("", ""))


@pytest.fixture(autouse=True)
def _pin_single_claude_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the developer's REAL Claude accounts.

    21 test files never set ``CLAUDE_HOME``, so an un-pinned ``load_config()`` would
    read the developer's real ``config.toml`` and could pick up their real
    ``claude_accounts`` — routing usage writes at the actual ``~/.claude`` tree. Pin
    ``config.claude_config_dirs`` to the single default account (``{"private":
    claude_home()}``, which honours each test's tmp ``CLAUDE_HOME``) and clear
    ``CLAUDE_CONFIG_DIR`` so ``_account_from_env`` deterministically falls back to the
    sole account. Also clear ``CCC_HOME`` so ``app_home()`` (now routed through
    ``ccc_home()``) still resolves under each test's tmp ``CLAUDE_HOME`` rather than a
    stray value in the developer's shell. Tests needing multiple accounts override this
    fixture explicitly.
    """
    from command_center import config as _config  # pylint: disable=import-outside-toplevel

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CCC_HOME", raising=False)
    monkeypatch.setattr(_config, "claude_config_dirs", lambda: {"private": _config.claude_home()})


@pytest.fixture(autouse=True)
def _isolate_vault_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the real Obsidian vault.

    The future-job files and the capture pad default to real paths under
    ``~/obsidian/01-llm/ccc-tasks/``. A test that reaches ``config.load_config()``
    indirectly (e.g. ``daemon.run_once``, CLI handlers) would otherwise export
    its fixture sessions into the developer's actual vault — which happened once:
    daemon tests isolated the store via ``CLAUDE_HOME`` but ``run_once``'s
    internal ``load_config()`` still pointed the (since retired, tp#2266) mirror
    pass at the real dirs, replacing the real mirrors with fixture jobs until the
    daemon healed them. This wrapper rewrites the vault-path keys on every loaded config;
    tests that build ``Config(...)`` explicitly keep their own values (and the
    resolver-side guard in :mod:`command_center.config` fails loudly for any
    future leak vector this wrapper cannot see).

    ``repo_root`` is blanked for the same reason: it outranks ``$GIT_BASE`` in
    :func:`command_center.repos.repo_root`, so on a machine whose real config sets
    it, every fixture that points ``$GIT_BASE`` at a fake tree (``test_repos``,
    ``test_core``) would silently resolve against the developer's actual repo tree.
    Blanking it makes the ``$GIT_BASE`` monkeypatch the effective knob under test.
    """
    from command_center import config as _config  # pylint: disable=import-outside-toplevel

    real_load = _config.load_config

    def _tmp_vaulted() -> _config.Config:
        cfg = real_load()
        vault = tmp_path / "vault"
        cfg.vault_root = str(vault)
        cfg.future_dir = str(vault / "01-llm" / "ccc-tasks" / "future")
        cfg.delete_dir = str(vault / "01-llm" / "ccc-tasks" / "delete")
        cfg.future_pad = str(vault / "01-llm" / "ccc-tasks" / "new-prompt.md")
        cfg.repo_root = ""  # let each test's $GIT_BASE monkeypatch govern the repo tree
        return cfg

    monkeypatch.setattr(_config, "load_config", _tmp_vaulted)


@pytest.fixture(autouse=True)
def _isolate_llm_staff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the release-locks staff close guard off the developer's real llm-staff state.

    Every ``release-locks`` call ``lstat()``s ``$STAFF_STATE/released/<agent>/<sid>.json``
    and, on a marker hit, runs ``$STAFF_BIN lease -s -j``. Pin the state dir under
    ``tmp_path`` and point ``STAFF_BIN`` at a path that does not exist, so no test can read
    a real marker or run the real ``staff``; tests of the guard re-point both
    (``tests/test_staff_close_guard.py``). The guard's own env knobs are cleared too.
    """
    monkeypatch.setenv("STAFF_STATE", str(tmp_path / "staff-state"))
    monkeypatch.setenv("STAFF_BIN", str(tmp_path / "no-such-staff"))
    monkeypatch.delenv("CC_NO_STAFF_CLOSE_GUARD", raising=False)
    monkeypatch.delenv("CC_STAFF_CLOSE_GUARD_AGENTS", raising=False)


@pytest.fixture(autouse=True)
def _isolate_mem_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every launch path off the real shared-memory service.

    The Claude launch renderings (``accounts.session_apply_to_environ`` & co.) and the Codex
    runner mint ``mem token -l <launcher> -t`` (:mod:`command_center.mem_token`). Point
    ``MEM_BIN`` at a path that does not exist, so no test runs the real ``mem``, and clear
    an ambient ``MEM_TOKEN`` / ``MEM_LAUNCHER`` (a suite run inside a ccc session has them)
    — set-then-delete, so a value a launch path writes into ``os.environ`` is undone too.
    ``tests/test_mem_token.py`` re-points ``MEM_BIN`` at a fake.
    """
    monkeypatch.setenv("MEM_BIN", str(tmp_path / "no-such-mem"))
    for name in ("MEM_TOKEN", "MEM_LAUNCHER", "STAFF_AGENT"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _allow_headless_start_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the exec-path tests run without a pseudo-terminal.

    ``cmd_start_job`` / ``cmd_resume`` refuse to ``execvp`` claude when this process
    has no TTY (they open a real tab instead) — without that guard a job launched from
    a non-interactive shell degrades into a headless one-shot whose row the daemon then
    prunes, so it vanishes from ccc entirely. Under pytest stdin/stdout are captured, so
    every existing test that asserts on the exec argv would take the tab branch instead.
    Setting the documented opt-out restores the old behaviour suite-wide; the tests that
    exercise the guard itself (``test_start_job_tty.py``) delete this var again.
    """
    monkeypatch.setenv("CCC_START_JOB_HEADLESS", "1")


@pytest.fixture(autouse=True)
def _reset_config_memo() -> None:
    """Drop the ``load_config`` memo before every test.

    The memo is keyed on ``(config path, mtime_ns, size)``, so the per-test ``CLAUDE_HOME``
    pin already keeps tests apart; resetting it here makes that isolation structural
    rather than a side effect of every test getting a distinct ``tmp_path``.
    """
    from command_center import config as _config  # pylint: disable=import-outside-toplevel

    _config.invalidate_config_cache()


# --------------------------------------------------------------------------- #
# Three Codex seats — the fixture the runner / seat-order tests share
#
# `quota._canonical_codex_homes()` hard-codes `default = Path.home()/".codex"`, so a
# seat fixture can only be hermetic under a TEMP $HOME. Everything below therefore
# builds a whole fake account (temp HOME + temp CCC_HOME) and hands back the env a
# subprocess needs; in-process tests additionally patch `Path.home`.
# --------------------------------------------------------------------------- #
def _jwt(email: str) -> str:
    """A syntactically valid, unsigned JWT whose payload carries *email*.

    ``usage.codex_account_email`` decodes ``auth.json``'s ``tokens.id_token`` to name
    the account behind a seat; without three base64url segments it reports nothing and
    every seat renders as "unknown account".
    """

    def seg(data: dict) -> str:
        raw = base64.urlsafe_b64encode(json.dumps(data).encode("utf-8")).decode("ascii")
        return raw.rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg({'email': email})}.signature"


@dataclass
class SeatFixture:
    """Three configured Codex seats plus the fake-codex control channel."""

    home: Path  # the temp $HOME (default seat lives at $HOME/.codex)
    ccc_home: Path  # the temp $CCC_HOME (config.toml + cooldowns.json)
    seats: dict[str, Path]  # label -> CODEX_HOME
    control: Path  # $FAKE_CODEX_CONTROL (scenario per home)
    log: Path  # $FAKE_CODEX_LOG (one JSON line per fake-codex call)
    cic_config: Path  # $CODEX_IN_CLAUDE_CONFIG (the account pin lives here)
    workdir: Path  # a git-free directory to point `-C` at

    def scenarios(self, **by_label: object) -> None:
        """Script the fake codex per seat: ``fixture.scenarios(private="refuse_quota")``.

        A value may be a bare scenario name or a dict (``{"scenario": …, "reply": …,
        "resets_at": …}``); an unscripted seat answers ``ok``.
        """
        table = {str(self.seats[label]): value for label, value in by_label.items()}
        self.control.write_text(json.dumps(table), encoding="utf-8")

    def reorder(self, *labels: str) -> None:
        """Rewrite ``codex_seat_order`` (and drop the config memo) for this fixture.

        Write tests need ``de`` to lead: it is the only seat whose ``config.toml``
        declares ``hardened-rw``, so a write run on any other seat is refused before
        codex is ever launched.
        """
        from command_center import config as _config  # pylint: disable=import-outside-toplevel

        path = self.ccc_home / "command-center" / "config.toml"
        ranked = ", ".join(f'"{label}"' for label in labels)
        lines = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.startswith("codex_seat_order")
        ]
        path.write_text("\n".join([*lines, f"codex_seat_order = [{ranked}]"]) + "\n", "utf-8")
        _config.invalidate_config_cache()

    def measure(self, *labels: str, used_pct: float = 20.0, week_offset: int = 5 * 86400) -> None:
        """Leave a fresh 5h + weekly reading in each named seat's rollouts (all = every seat).

        A seat with no weekly window is UNMEASURED, and since the fill policy landed a
        WRITE run refuses to start on one (plan D5) — a seat that might refuse mid-edit
        leaves a worktree to review. Tests about write behaviour therefore need seats
        that are measurably healthy; tests about ROUTING deliberately leave them
        unmeasured, which is the fixture's default.
        """
        now = int(time.time())
        for label in labels or tuple(self.seats):
            day = self.seats[label] / "sessions" / "2026" / "09" / "09"
            day.mkdir(parents=True, exist_ok=True)
            (day / "rollout-2026-09-09T09-00-00-measure.jsonl").write_text(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "rate_limits": {
                                "primary": {
                                    "used_percent": used_pct,
                                    "resets_at": now + 3600,
                                    "window_minutes": 300,
                                },
                                "secondary": {
                                    "used_percent": used_pct,
                                    "resets_at": now + week_offset,
                                    "window_minutes": 10080,
                                },
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        from command_center import usage as _usage  # pylint: disable=import-outside-toplevel

        _usage._codex_cache.clear()  # noqa: SLF001

    def forget_attempts(self) -> None:
        """Wipe the per-seat attempt ledger — the fill policy's round-robin memory.

        A second PHASE in one test is a fresh scenario, but the ledger is not: an
        attempt recorded by phase 1 moves phase 2's probe onto another seat. Clearing it
        makes the phase start from the canonical ranking again.
        """
        from command_center import quota as _quota  # pylint: disable=import-outside-toplevel

        _quota._seat_attempts_path().unlink(missing_ok=True)  # noqa: SLF001

    def reset_log(self) -> None:
        """Forget every recorded fake-codex call (a second phase in one test)."""
        self.log.unlink(missing_ok=True)

    def calls(self) -> list[dict]:
        """Every fake-codex invocation so far, in order."""
        try:
            text = self.log.read_text(encoding="utf-8")
        except OSError:
            return []
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def call_homes(self) -> list[str]:
        """The seat LABELS the fake was invoked under, in order — the hop trace."""
        by_path = {str(path): label for label, path in self.seats.items()}
        return [by_path.get(call["home"], call["home"]) for call in self.calls()]

    def stdin_of(self, index: int) -> str:
        """The prompt the *index*-th (1-based) fake-codex call received on stdin."""
        return Path(f"{self.log}.stdin.{index}").read_text(encoding="utf-8")

    def env(self, **extra: str) -> dict[str, str]:
        """A scrubbed environment for a SUBPROCESS run against this fixture."""
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("CODEX_HOME", "CCC_NO_CODEX", "CODEX_IN_CLAUDE_IGNORE_QUOTA")
        }
        env.update(
            {
                "HOME": str(self.home),
                "CCC_HOME": str(self.ccc_home),
                "CLAUDE_HOME": str(self.ccc_home),
                "CODEX_IN_CLAUDE_CONFIG": str(self.cic_config),
                "CODEX_IN_CLAUDE_RUNS_DIR": str(self.home / "runs"),
                "CODEX_IN_CLAUDE_COST_LOG": str(self.home / "cost-history.jsonl"),
                "CODEX_IN_CLAUDE_SLOT_DIR": str(self.home / "slots"),
                "FAKE_CODEX_CONTROL": str(self.control),
                "FAKE_CODEX_LOG": str(self.log),
            }
        )
        env.update(extra)
        return env


_SEAT_CONFIGS = {
    # label: (extra config.toml body, e-mail)
    "default": ("", "team@example.org"),
    "private": ('[mcp_servers.alpha]\ncommand = "true"\n', "private@example.org"),
    "de": (
        '[permissions.hardened-rw]\nextends = ":workspace"\n\n'
        '[mcp_servers.beta]\ncommand = "true"\n\n'
        '[mcp_servers.gamma]\ncommand = "true"\n',
        "de@example.org",
    ),
}


def make_three_seats(tmp_path: Path, order: list[str] | None = None) -> SeatFixture:
    """Build the three-seat account under *tmp_path* (no monkeypatching).

    Each seat gets a DIFFERENT ``config.toml`` on purpose: only ``de`` declares
    ``hardened-rw`` (so a write run on another seat is refused before launch), and the
    three declare different MCP servers — which is what proves the runner rebuilds the
    argv per seat instead of reusing the first seat's flags.
    """
    home = tmp_path / "acct"
    seats = {
        "default": home / ".codex",
        "private": home / "seats" / "private",
        "de": home / "seats" / "de",
    }
    for label, path in seats.items():
        path.mkdir(parents=True, exist_ok=True)
        extra, email = _SEAT_CONFIGS[label]
        (path / "config.toml").write_text(
            'default_permissions = "hardened-ro"\n\n'
            '[permissions.hardened-ro]\nextends = ":read-only"\n\n' + extra,
            encoding="utf-8",
        )
        (path / "auth.json").write_text(
            json.dumps(
                {
                    "auth_mode": "chatgpt",
                    "tokens": {"id_token": _jwt(email), "access_token": "x", "account_id": "a"},
                }
            ),
            encoding="utf-8",
        )
    ccc_home = tmp_path / "ccc"
    (ccc_home / "command-center").mkdir(parents=True, exist_ok=True)
    listed = order if order is not None else ["private", "de", "default"]
    ranked = ", ".join(f'"{label}"' for label in listed)
    (ccc_home / "command-center" / "config.toml").write_text(
        f'codex_home_private = "{seats["private"]}"\n'
        f'codex_homes_extra = ["de={seats["de"]}"]\n'
        f"codex_seat_order = [{ranked}]\n"
        "codex_usage = false\n",
        encoding="utf-8",
    )
    workdir = tmp_path / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    return SeatFixture(
        home=home,
        ccc_home=ccc_home,
        seats=seats,
        control=tmp_path / "fake-codex-control.json",
        log=tmp_path / "fake-codex-log.jsonl",
        cic_config=tmp_path / "codex-in-claude.json",
        workdir=workdir,
    )


@pytest.fixture()
def three_seats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SeatFixture:
    """The three-seat account, wired into THIS process (temp HOME included).

    ``Path.home()`` is patched as well as ``$HOME``: ``quota._canonical_codex_homes``
    calls it directly, so an env-only pin would still resolve the developer's real
    ``~/.codex`` as the default seat and read their actual credentials.
    """
    from command_center import (  # pylint: disable=import-outside-toplevel
        codex_launch,
        config,
        usage,
    )

    fixture = make_three_seats(tmp_path)
    for key, value in fixture.env().items():
        if key in (
            "HOME",
            "CCC_HOME",
            "CLAUDE_HOME",
            "CODEX_IN_CLAUDE_CONFIG",
            "CODEX_IN_CLAUDE_RUNS_DIR",
            "CODEX_IN_CLAUDE_COST_LOG",
            "CODEX_IN_CLAUDE_SLOT_DIR",
            "FAKE_CODEX_CONTROL",
            "FAKE_CODEX_LOG",
        ):
            monkeypatch.setenv(key, value)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CCC_NO_CODEX", raising=False)
    monkeypatch.delenv("CODEX_IN_CLAUDE_IGNORE_QUOTA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fixture.home))
    monkeypatch.setattr(
        codex_launch,
        "resolve_codex",
        lambda: str(Path(__file__).parent / "fakes" / "fake_codex.py"),
    )
    config.invalidate_config_cache()
    usage._codex_cache.clear()  # noqa: SLF001
    usage._codex_email_cache.clear()  # noqa: SLF001
    return fixture


# --------------------------------------------------------------------------- #
# A fake iTerm2 websocket server for the real ``iterm2.Connection`` (tp#1875, shared since
# tp#1876 B1). No real iTerm is reached.
# --------------------------------------------------------------------------- #
class _FakeIterm:
    """A websocket server that answers nothing and records how each client left."""

    def __init__(self) -> None:
        self.closes: list[int | None] = []
        self.done = threading.Event()
        self._server = serve(self._handler, "127.0.0.1", 0)
        self.port = int(self._server.socket.getsockname()[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _handler(self, ws: ServerConnection) -> None:
        try:
            for _message in ws:
                pass
        except ConnectionClosed:
            pass
        self.closes.append(ws.close_code)
        self.done.set()

    def stop(self) -> None:
        self._server.shutdown()
        self._thread.join(timeout=5)


@pytest.fixture(name="fake_iterm")
def fake_iterm_fixture(monkeypatch: pytest.MonkeyPatch) -> Iterator[_FakeIterm]:
    """``iterm2.Connection.async_create`` connects to the fake server, as the package does."""
    from command_center import iterm_conn  # pylint: disable=import-outside-toplevel

    assert _iterm2 is not None
    server = _FakeIterm()

    async def async_create() -> Any:
        connection = _iterm2.Connection()
        connection.websocket = await websockets.legacy.client.connect(
            f"ws://127.0.0.1:{server.port}", ping_interval=None, close_timeout=0
        )
        loop = asyncio.get_running_loop()
        reader = asyncio.ensure_future(connection._async_dispatch_forever(connection, loop))
        setattr(connection, iterm_conn.DISPATCH_ATTR, reader)
        return connection

    monkeypatch.setattr(_iterm2.Connection, "async_create", staticmethod(async_create))
    yield server
    server.stop()


# --------------------------------------------------------------------------- #
# A fake ``iterm2`` package (no socket) for ``iterm_api`` link tests (tp#70, shared since
# tp#1876 B2 by test_iterm_link.py and test_tabsymbol.py).
# --------------------------------------------------------------------------- #
class _AuthError(Exception):
    pass


def install_fake_iterm2(monkeypatch: pytest.MonkeyPatch, connect: Any) -> types.SimpleNamespace:
    """Install a minimal fake ``iterm2`` whose App singleton mimics the real one."""
    state = types.SimpleNamespace(instance=None, connects=0, env_seen=[], auth_calls=0)

    auth = types.ModuleType("iterm2.auth")
    auth.AuthenticationException = _AuthError  # type: ignore[attr-defined]

    def _authenticate(*_a: object, **_k: object) -> bool:
        state.auth_calls += 1
        return True

    auth.authenticate = _authenticate  # type: ignore[attr-defined]

    app_mod = types.ModuleType("iterm2.app")

    def _invalidate() -> None:
        state.instance = None

    app_mod.invalidate_app = _invalidate  # type: ignore[attr-defined]

    class _Connection:
        @staticmethod
        async def async_create() -> Any:
            state.connects += 1
            state.env_seen.append((os.environ.get("ITERM2_COOKIE"), os.environ.get("ITERM2_KEY")))
            # The real package calls auth.authenticate() when no cookie works.
            if os.environ.get("ITERM2_COOKIE") == "stale":
                try:
                    auth.authenticate(True)
                except _AuthError as exc:
                    raise ConnectionRefusedError("401") from exc
            return await connect(state.connects)

    async def _get_app(connection: Any, create_if_needed: bool = True) -> Any:
        del create_if_needed
        if state.instance is None:
            state.instance = types.SimpleNamespace(connection=connection)
        return state.instance

    pkg = types.ModuleType("iterm2")
    pkg.auth = auth  # type: ignore[attr-defined]
    pkg.app = app_mod  # type: ignore[attr-defined]
    pkg.Connection = _Connection  # type: ignore[attr-defined]
    pkg.async_get_app = _get_app  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "iterm2", pkg)
    monkeypatch.setitem(sys.modules, "iterm2.auth", auth)
    monkeypatch.setitem(sys.modules, "iterm2.app", app_mod)
    for name in ("ITERM2_COOKIE", "ITERM2_KEY"):
        monkeypatch.delenv(name, raising=False)
    return state
