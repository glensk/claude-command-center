"""Listed reading calls go to another program; every fault and every other call stays here."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from leanprobe import child_pythonpath

from command_center import passon

#: ``ccc`` with a ``cli`` that answers "old" and the size of its input.
_CCC = """
import sys
from command_center import entrypoint
import types
cli = types.ModuleType("command_center.cli")
cli.main = lambda args: print("old", *args, len(sys.stdin.read())) or 7
sys.modules["command_center.cli"] = cli
sys.exit(entrypoint.main())
"""
_NEW = '#!/bin/sh\necho "new $* $CCC_NO_FORWARD $(wc -c | tr -d " ")"\nexit 5\n'
_BACK = '#!/bin/sh\nexec "$OLD_PYTHON" -c "$OLD_CCC" "$@"\n'
_BIG = "x" * 200_000  # more than a pipe holds


class _Setup:
    """A home with both settings, a list and a program that answers "new"."""

    def __init__(self, root: Path) -> None:
        self.app = root / "command-center"
        self.app.mkdir()
        self.program = root / "other"
        self.program.write_text(_NEW)
        self.program.chmod(0o755)
        self.list = root / "commands"
        (self.app / "config.toml").write_text(
            f'pass_on_program = "{self.program}"  # the other one\npass_on_list = "{self.list}"\n'
        )

    def call(self, *args: str, **env: str) -> tuple[int, str]:
        """Exit code and output of ``ccc`` *args* in a process of its own."""
        base = {k: v for k, v in os.environ.items() if not k.startswith("CCC_")}
        base.update(CCC_HOME=str(self.app.parent), PYTHONPATH=child_pythonpath(base))
        base.update(CCC_NO_COUNT="1", OLD_PYTHON=sys.executable, OLD_CCC=_CCC, **env)
        done = subprocess.run(
            [sys.executable, "-c", _CCC, *args],
            input=_BIG,
            env=base,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.stderr == ""
        return done.returncode, done.stdout.strip()


@pytest.fixture(name="ccc")
def _ccc(tmp_path: Path) -> _Setup:
    return _Setup(tmp_path)


def test_a_listed_call_is_passed_on_whole_and_never_in_a_circle(ccc: _Setup) -> None:
    """Arguments, exit code or a part of the input lost; a call handed back for ever."""
    ccc.list.write_text("# forms\njobs -j\n")
    assert ccc.call("jobs", "-j") == (5, f"new jobs -j 1 {len(_BIG)}")
    ccc.program.write_text(_BACK)
    assert ccc.call("jobs", "-j") == (7, f"old jobs -j {len(_BIG)}")


@pytest.mark.parametrize(
    "fault",
    "empty no-list off missing not-executable no-format cut binary unset folder refused".split(),
)
def test_every_fault_leaves_the_answer_here(ccc: _Setup, fault: str) -> None:
    """A switched-off list or a broken program that fails a call instead of leaving it here."""
    ccc.list.write_text("jobs -j\n")
    if fault == "empty":
        ccc.list.write_text("")
    elif fault == "no-list":
        ccc.list.unlink()
    elif fault == "off":
        (ccc.list.parent / "off").touch()
    elif fault == "missing":
        ccc.program.unlink()
    elif fault == "not-executable":
        ccc.program.chmod(0o644)
    elif fault == "no-format":
        ccc.program.write_text("no program")
    elif fault == "cut":  # the first bytes of a real program
        ccc.program.write_bytes(Path("/bin/ls").read_bytes()[:10])
    elif fault == "binary":
        ccc.list.write_bytes(b"jobs -j\n\xff\xfe\n")
    elif fault == "unset":
        (ccc.app / "config.toml").write_text(f'pass_on_list = "{ccc.list}"\n')
    elif fault == "folder":
        ccc.list.unlink()
        ccc.list.mkdir()
    else:
        ccc.list.write_text("jobs -j --start\n")
    assert ccc.call("jobs", "-j") == (7, f"old jobs -j {len(_BIG)}")


@pytest.mark.parametrize(
    ("line", "call", "fit"),
    [
        ("lineage -j -s", "lineage -s ID -j", True),
        ("lineage -j --session", "lineage --session=ID -j", True),
        ("user-aims -j -s", "user-aims -s A -j -s B", True),
        ("ls", "ls", True),
        ("lineage -j -s", "lineage -s ID", False),  # one less
        ("lineage -s", "lineage -s ID -j", False),  # one more
        ("lineage -j -s", "lineage -j -s A -s B", False),
        ("lineage -j -s", "lineage -j -sID", False),
        ("lineage -j -s", "lineage -j --session ID", False),
        ("lineage -j --session", "lineage -j --sess ID", False),
        ("lineage -j -s", "lineage -j -s", False),
        ("lineage -j -s", "lineage -s -j", False),
        ("sessions --json", "sessions --json=1", False),
        ("sessions -j", "sessions -j word", False),
        ("sessions -j", "sessions -j --", False),
        ("sessions -j", "headless -j", False),
    ],
)
def test_a_call_fits_only_its_exact_form(line: str, call: str, fit: bool) -> None:
    """A call with an option the list does not name that reaches the other program."""
    assert passon.fits(passon.form(line), call.split()) is fit


@pytest.mark.parametrize(
    "line",
    """job-account -j|quota -j -n|quota -F|quota --refresh|hook pre-tool-use|resume|sessions -h
    |inspect -j -s|lineage -j -s ID|claude-usage""".split("|"),
)
def test_a_form_that_does_more_than_read_is_refused(line: str) -> None:
    """A list line that hands choosing an account, the network or a write to the program."""
    with pytest.raises(ValueError):
        passon.form(line)


def test_the_check_names_each_refused_line(
    ccc: _Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused line that nobody is told about looks like one that is passed on."""
    monkeypatch.setenv("CCC_HOME", str(ccc.app.parent))
    ccc.list.write_text("jobs -j\nquota -n\n")
    assert passon.main([]) == 1
    out = capsys.readouterr().out
    assert "passed on: jobs -j\n" in out and "refused: quota -n (" in out


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("pass_on_list = '/a'", "/a"),
        ('x = [["k", "v"]]\n[["a"]]\npass_on_list="/a" # c', "/a"),
        ('[table]\npass_on_list = "/a"', ""),
        ('pass_on_list = "/a\\u0041"', ""),
        ('pass_on_list = "/a" b', ""),
        ("pass_on_list = 1", ""),
        ('# pass_on_list = "/a"', ""),
    ],
)
def test_a_setting_is_read_only_when_it_is_clear(text: str, value: str) -> None:
    """A commented-out setting or one of another table that switches passing on."""
    assert passon.setting(text, "pass_on_list") == value
