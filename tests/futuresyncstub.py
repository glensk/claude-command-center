"""The faked future-sync environment shared by the ``test_futuresync*.py`` modules.

Its ``env`` fixture reaches the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from futurestub import FutureEnv, future_env

from command_center import futuresync
from command_center.future_files import serialize
from command_center.models import Session
from command_center.store import Store


@dataclass
class Env(FutureEnv):
    store: Store


@pytest.fixture(name="env")
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    fe = future_env(tmp_path, monkeypatch)
    store = Store(tmp_path / "claude" / "command-center" / "state.db")
    yield Env(**vars(fe), store=store)
    store.close()


def _session(env: Env, session_id: str) -> Session:
    session = env.store.get(session_id)
    assert session is not None
    return session


def _abs(env: Env, session_id: str) -> Path:
    session = _session(env, session_id)
    assert session.future_file
    return futuresync._abs_path(env.cfg, session.future_file)


def _new_draft(env: Env, aim: str, *, repo: str = "home/ccc", prompt: str | None = None) -> str:
    session_id = str(uuid.uuid4())
    env.store.create_draft(session_id, str(env.git_base / repo), aim, prompt=prompt)
    return session_id


def _trust_repo(env: Env, repo: str = "home/ccc") -> None:  # pylint: disable=redefined-outer-name
    """Trust ``env.git_base/<repo>`` for the default account under the test HOME (tp#1528).

    The launch toggle only CHECKS folder trust (registration grants it), so every test
    that expects a spawn trusts its job's folder first, as a registration would.
    """
    from command_center import accounts

    folder = env.git_base / repo
    folder.mkdir(parents=True, exist_ok=True)
    accounts.ensure_trusted("", folder)
    assert accounts.is_trusted("", folder, ancestors=True)


def _import_phone_job(env: Env) -> str:  # pylint: disable=redefined-outer-name
    """A ``ready`` phone job file in ``home/ccc``, imported by one sync; returns its id."""
    sid = str(uuid.uuid4())
    ready = env.future_dir / "home" / "ccc" / "phone.md"
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.write_text(
        serialize(session_id=sid, aim="From the phone", status="ready", repo="home/ccc"),
        encoding="utf-8",
    )
    assert futuresync.run_sync(env.store, env.cfg).registered == [sid]
    return sid
