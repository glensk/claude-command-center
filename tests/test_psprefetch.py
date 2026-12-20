"""The early ``ps`` read of ``ccc ls`` (:mod:`command_center.psprefetch`, tp#3541)."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from command_center import psprefetch
from command_center.adapters import claude as claude_mod


def test_display_read_takes_the_prefetched_ps_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: the live rows' background-task check waited 0.3-0.5 s on its own ``ps``
    child at the end of ``ccc ls``. The read started at launch is handed to the first
    display read, exactly once; a veto read never takes it, and a stale one is dropped."""
    calls: list[tuple[str, ...]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=f"{len(calls)} 1 cmd\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    psprefetch.start()
    psprefetch._pending["thread"].join()  # noqa: SLF001  # deterministic call order
    with claude_mod.veto_ps_reads():
        veto = claude_mod._read_ps_children()  # noqa: SLF001
    first = claude_mod._read_ps_children()  # noqa: SLF001
    second = claude_mod._read_ps_children()  # noqa: SLF001
    assert veto is not None and first is not None and second is not None
    assert [veto.stdout, first.stdout, second.stdout] == ["2 1 cmd\n", "1 1 cmd\n", "3 1 cmd\n"]
    assert calls == [psprefetch.PS_ARGV] * 3

    psprefetch.start()
    pending = psprefetch._pending  # noqa: SLF001
    pending["thread"].join()
    pending["started"] -= psprefetch.MAX_AGE_S + 1
    assert psprefetch.take() is None
    assert len(calls) == 4
