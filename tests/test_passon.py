"""Listed calls go to another program; every fault and every other call stays here."""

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
    # Under another name: macOS may still be checking the program just started, and its
    # checking service can crash when that file is changed.
    back, config = ccc.program.with_name("back"), ccc.app / "config.toml"
    back.write_text(_BACK)
    back.chmod(0o755)
    config.write_text(config.read_text().replace(str(ccc.program), str(back)))
    assert ccc.call("jobs", "-j") == (7, f"old jobs -j {len(_BIG)}")


@pytest.mark.parametrize(
    "fault",
    """empty no-list off missing not-executable no-format zeros no-interpreter binary unset folder
    refused""".split(),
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
    elif fault == "zeros":  # not a real program cut short: macOS's checking service can crash on it
        ccc.program.write_bytes(bytes(9000))
    elif fault == "no-interpreter":
        ccc.program.write_text("#!/made-up/nowhere\n")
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
        ("mark-done", "mark-done", True),
        ("mark-done --close -q", "mark-done -q --close", True),
        ("mark-done -u -q --session", "mark-done -u -q --session ID", True),
        ("name -j -s NAME", "name -j -s ID NAME", True),
        ("set-aim-eta -s ETA", "set-aim-eta -s ID 3h", True),
        ("tab-symbol -D -T -C", "tab-symbol -D on -T /dev/tty1 -C green", True),
        ("tab-symbol -p PATH", "tab-symbol -p /a", True),
        ("mark-done -c", "mark-done -c --force", False),
        ("mark-done -c", "mark-done -c word", False),
        ("mark-done --session", "mark-done --session=ID", False),
        ("mark-done --session", "mark-done -s ID", False),
        ("name -j -s", "name -j -s ID NAME", False),
        ("name -j -s NAME", "name -j -s ID", False),
        ("name -s NAME", "name -s ID NAME WORD", False),
        ("set-aim-eta -s ETA", "set-aim-eta -s ID --clear", False),
        ("tab-symbol -D -T", "tab-symbol -D maybe -T /dev/tty1", False),
        ("tab-symbol -k -T", "tab-symbol -k", False),
    ],
)
def test_a_call_fits_only_its_exact_form(line: str, call: str, fit: bool) -> None:
    """A call with an option the list does not name that reaches the other program."""
    assert passon.fits(passon.form(line), call.split()) is fit


@pytest.mark.parametrize(
    "line",
    """job-account -j|quota -j -n|quota -F|quota --refresh|hook pre-tool-use|resume|sessions -h
    |inspect -j -s|lineage -j -s ID|claude-usage|config|config set|set-aim|set-aim --first TEXT
    |set-aim WORD|set-aim-eta --clear|name -R -s|name -s|mark-done -c -u|mark-done -s
    |tab-symbol --sync|tab-symbol -D|tab-symbol -D -W -T""".split("|"),
)
def test_a_form_outside_both_tables_is_refused(line: str) -> None:
    """A list line that hands choosing an account, the network or an unknown write over."""
    with pytest.raises(ValueError):
        passon.form(line)


def test_a_writing_call_runs_once_whatever_becomes_of_it(ccc: _Setup) -> None:
    """A write done twice: by the program that was killed after it, then by this one."""
    ccc.list.write_text("set-aim --session TEXT\n")
    wrote = ccc.list.with_name("wrote")
    ccc.program.write_text(f'#!/bin/sh\nprintf "%s\\n" "$#" "$@" >>"{wrote}"\nkill -9 $$\n')
    text = "two words, $HOME\nand -f --first"
    assert ccc.call("set-aim", "--session", "ID", text) == (-9, "")
    assert wrote.read_text() == f"4\nset-aim\n--session\nID\n{text}\n"


@pytest.mark.parametrize(
    "call",
    [
        ("set-aim", "-f", "text"),
        ("set-aim", "text", "--first"),
        ("set-aim", "--first"),
        ("set-aim", "-text"),
        ("set-aim", "--", "-text"),
        ("set-aim", ""),
        ("set-aim", "two", "words"),
        ("mark-done", "-c", "-x"),
        ("mark-done", "--clos"),
        ("config", "get", "launcher"),
        ("config", "set", "launcher", "x"),
    ],
)
def test_a_writing_call_outside_the_table_stays_here(ccc: _Setup, call: tuple[str, ...]) -> None:
    """A call that this ccc alone understands, or ought to refuse, writes in the other program."""
    ccc.list.write_text("set-aim TEXT\nmark-done\nmark-done -c\nconfig\nconfig TEXT\n")
    assert ccc.call(*call) == (7, " ".join(["old", *call, str(len(_BIG))]))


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
