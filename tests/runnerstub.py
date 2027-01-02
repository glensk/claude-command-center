"""Shared namespaces and fakes of the Codex runner tests (``test_codex_runner*.py``).

Its ``runner_known_model`` fixture (the offline model catalog) reaches the tests through
``pytest_plugins`` in ``conftest.py``; each module requests it with ``pytestmark``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import SeatFixture

from command_center import codex_in_claude as cic

_MODEL = "gpt-5.6-sol"

# A ChatGPT-login seat refusing ``_MODEL``: the scripted fake-codex scenario.
_CHATGPT_MODEL_REFUSAL = {
    "scenario": "scripted",
    "rc": 1,
    "stdout": [
        json.dumps(
            {
                "type": "error",
                "message": f"The '{_MODEL}' model is not supported when using Codex "
                "with a ChatGPT account.",
            }
        )
    ],
}


@pytest.fixture(name="runner_known_model")
def _known_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the model catalog offline — `valid_slug` must not shell out to codex."""
    monkeypatch.setattr(
        cic,
        "list_models",
        lambda **_: [{"slug": _MODEL, "visibility": "list", "default_reasoning_level": "medium"}],
    )


def _run_ns(seats: SeatFixture, **kw: object) -> argparse.Namespace:
    """A `run` argv namespace pointed at the fixture's workdir."""
    base: dict[str, object] = {
        "prompt": "reply OK",
        "cwd": str(seats.workdir),
        "model": _MODEL,
        "effort": "low",
        "timeout": 60,
        "idle_timeout": 0,
        "purpose": "test",
        "max_attempts": 0,
        "persist": False,
        "ignore_quota": False,
        "ephemeral": False,
        "headroom": False,
        "min_remaining": None,
        "json": True,
    }
    base.update(kw)
    return argparse.Namespace(**base)


def _delegate_ns(seats: SeatFixture, **kw: object) -> argparse.Namespace:
    """A `delegate` argv namespace pointed at the fixture's workdir."""
    base: dict[str, object] = {
        "prompt": "do the thing",
        "write": False,
        "scout": False,
        "cwd": str(seats.workdir),
        "round": 1,
        "feedback": None,
        "model": _MODEL,
        "purpose": "delegate",
        "effort": "low",
        "timeout": 60,
        "idle_timeout": 0,
        "max_concurrent": 0,  # <=0 disables the flock gate: never touch a real slot dir
        "resume": None,
        "no_repo_map": True,
        "repo_map": None,
        "show_prompt": False,
        "max_attempts": 0,
        "ignore_quota": False,
        "headroom": False,
        "min_remaining": None,
    }
    base.update(kw)
    return argparse.Namespace(**base)


def _run_fallback(
    seats: SeatFixture, build_cmd: Callable[..., list[str]], **kw: Any
) -> cic.RunResult:
    """``run_with_fallback`` itself, in the fixture's workdir; *kw* adds or replaces arguments."""
    base: dict[str, Any] = {
        "prompt": "hi",
        "workdir": str(seats.workdir),
        "total_timeout": 60,
        "idle_timeout": 0,
        "purpose": "test",
        "model": _MODEL,
        "effort": "low",
        "heartbeat_meta": {},
    }
    return cic.run_with_fallback(build_cmd=build_cmd, **(base | kw))


def _capture_exec(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Replace the start of Codex by a run that answers ``ok``; ``["cmd"]`` is its last argv."""
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    return captured


def _debate_run_args(
    seats: SeatFixture, debate_id: str, round_no: int, *extra: str
) -> argparse.Namespace:
    """``run -j`` parsed by the REAL parser: debate *debate_id* round *round_no*, + *extra*."""
    head = ["run", "-j", "-C", str(seats.workdir), "-m", _MODEL, "-e", "low", "-t", "60"]
    debate = ["-i", "0", "-p", "debate", "-D", debate_id, "-R", str(round_no)]
    return cic.build_parser().parse_args([*head, *debate, *extra, "reply OK"])


def _envelope(capsys: pytest.CaptureFixture[str]) -> dict:
    """The single JSON object `run -j` prints."""
    out = capsys.readouterr().out.strip().splitlines()
    return json.loads(out[-1])


def _fake_exec(seats: SeatFixture, scenario: str) -> tuple[str, dict[str, str]]:
    """``(fake codex path, env)`` for a direct ``_exec_codex`` on seat ``private``."""
    seats.scenarios(private=scenario)
    env = {**os.environ, "CODEX_HOME": str(seats.seats["private"])}
    return str(Path(__file__).parent / "fakes" / "fake_codex.py"), env


@contextmanager
def _watch_heartbeat(heartbeat: Path, *, changes_only: bool = False) -> Iterator[list[dict]]:
    """Sample every *heartbeat* write while the block runs; yields the growing snapshot list.

    *changes_only* keeps a snapshot only when it differs from the previous one.
    """
    seen: list[dict] = []
    done = threading.Event()

    def watch() -> None:
        while not done.is_set():
            try:
                snap = json.loads(heartbeat.read_text(encoding="utf-8"))
                if not (changes_only and seen and snap == seen[-1]):
                    seen.append(snap)
            except (OSError, ValueError):
                pass
            done.wait(0.05)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield seen
    finally:
        done.set()
        watcher.join(timeout=3)


def _fake_codex_path(tmp_path: Path) -> str:
    """A ``$PATH`` whose first entry provides ``codex`` = the fake (for subprocess runs)."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    link = bindir / "codex"
    if not link.exists():
        link.symlink_to(Path(__file__).parent / "fakes" / "fake_codex.py")
    return f"{bindir}:{os.environ['PATH']}"
