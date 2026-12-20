"""Run a short external command and return its stripped stdout (shared by ``cli`` and ``peek``)."""

from __future__ import annotations

import subprocess


def run_stdout(argv: list[str], timeout: float = 5) -> str | None:
    """Stripped stdout of *argv*, or ``None`` when it cannot run, times out or prints nothing."""
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None
