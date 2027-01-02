"""A second program sees the answers of ``ccc quota``; the caller never notices it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from leanprobe import child_pythonpath

#: Hangs with every output open until the test says go, then keeps its input.
_HANGS = '#!/bin/sh\necho noise; echo noise >&2\nread -r _ < "$0.go"\ncat > "$0.got"\n'
_HANGS += 'echo done > "$0.go"\n'


def _ask(root: Path, program: str, *words: str) -> tuple[int, str, str]:
    app = root / "command-center"
    app.mkdir(exist_ok=True)
    (app / "config.toml").write_text(f'quota_compare_program = "{program}"\n')
    env = {"HOME": str(root), "CCC_HOME": str(root), "PATH": "/usr/bin:/bin"}
    env["CCC_NO_SEAT_ROWS"] = "1"
    env["PYTHONPATH"] = child_pythonpath(env)
    code = "import sys; from command_center.entrypoint import main; sys.exit(main())"
    done = subprocess.run(
        [sys.executable, "-c", code, "quota", *words],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return done.returncode, done.stdout, done.stderr


@pytest.mark.slow(reason="starts ccc in processes of their own")
@pytest.mark.parametrize("words", [["-b"], ["-p", "claude:private", "-j"], ["-p", "muse"]])
def test_the_caller_never_notices_the_program(tmp_path: Path, words: list[str]) -> None:
    """Regression: a program that hangs, prints or is broken reaches the answer or its waiter."""
    program = tmp_path / "other"
    program.write_text(_HANGS)
    program.chmod(0o755)
    broken = tmp_path / "broken"
    broken.write_bytes(b"\xcf\xfa\xed\xfe no program")
    broken.chmod(0o755)
    go = tmp_path / "other.go"
    os.mkfifo(go)
    alone = _ask(tmp_path, "", *words)
    for other in (str(tmp_path / "missing"), str(broken), "relative"):
        assert _ask(tmp_path, other, *words) == alone
    assert _ask(tmp_path, str(program), *words) == alone
    # only now, with the answer long in hand, may it go on: each side waits for the other
    go.write_text("go\n")
    assert go.read_text() == "done\n"
    given = json.loads((tmp_path / "other.got").read_text())
    assert (given["words"], given["out"], given["code"]) == (words, alone[1], alone[0])
    assert given["version"] == 1 and abs(time.time() - given["now"]) < 60
