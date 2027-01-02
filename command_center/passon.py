#!/usr/bin/env python3
"""Pass single calls of ``ccc`` on to another program, by a list. Off by default.

Two settings in config.toml: ``pass_on_program`` (the full path of a program that takes the
same arguments) and ``pass_on_list`` (the full path of a text file). Each line of that file is
one form: a command and its options, without values; ``#`` starts a comment line::

    lineage -j -s
    user-aims -j
    set-aim --session TEXT

``entrypoint.main`` asks :func:`run` before anything else. A call fits a form when it has
exactly these options, in any order, each spelled as on the list; an option more, one less, a
short option with its value attached, an abbreviation or a free word does not fit. A word in
capitals stands for one free word that does not begin with ``-``. The program then takes the
place of this process: same arguments, process number, output and unread input.

This ``ccc`` answers itself when a setting or the list is empty or missing, no form fits, a
file ``off`` lies beside the list, or the program is missing or cannot be started. The program
gets ``CCC_NO_FORWARD=1``; a ``ccc`` that sees it passes nothing on, so a program that hands
the call back never gets it again. Once started, the program owns the call: if it is killed,
nobody else answers. A call that writes therefore never runs twice, provided the program hands
it back only before its first write.

What may be listed: any options of a command in :data:`READING`, and the whole forms in
:data:`WRITING`. Any other line is refused and passes nothing on. Run this file to see what it
makes of the list.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import os
import sys

PROGRAM_KEY = "pass_on_program"
LIST_KEY = "pass_on_list"
STOP_ENV = "CCC_NO_FORWARD"

#: The commands that only read. ``=`` after an option: it takes a value; ``=*``: it may come
#: repeatedly. Never here: what picks an account, uses the network, writes, starts or hands over.
READING = {
    "aim": "--session= --format=",
    "headless": "-m= --min-age= -j --json",
    "inspect": "-s= --session= -b --batch -N --no-llm -j --json",
    "jobs": "-j --json",
    "lineage": "-s= --session= -j --json",
    "locks": "",
    "ls": "",
    "quota": "-p= --provider= -M= --model= -B --no-bars -w --wide -j --json",
    "sessions": "-j --json",
    "show": "-s= --session= -t --transcript -j --json",
    "user-aims": "-d= --days= -s=* --session=* -j --json",
}

#: The commands that write, each with its whole forms, separated by ``|``. In brackets: may be
#: left out; in capitals: a free word. The program must hand a call back before its first write
#: or not at all. Never here: what picks an account, uses the network, starts a job or hands over.
WRITING = {
    "mark-done": "[--session] [-c] [-q]|[--session] [--close] [-q]"
    "|-u [--session] [-q]|--undo [--session] [-q]",
    "name": "-j -s [NAME]|-s NAME",
    "set-aim": "[--session] TEXT",
    "set-aim-eta": "-s ETA|--session ETA|-s -g|--session -g",
    "tab-symbol": "-k -T|-i|-P|-p [PATH]|-D -T [-C]|-W -T [-C]",
}

#: The options of :data:`WRITING` with a value; after ``=`` the only values that fit, if named.
VALUES = {
    "--session": "=",
    "-C": "=",
    "-D": "=on|off",
    "-T": "=",
    "-W": "=on|off",
    "-i": "=",
    "-s": "=",
}


def setting(text: str, key: str) -> str:
    """The string *key* of config.toml's *text*, without loading a TOML parser; ``""`` if unclear.

    Read are plain ``key = "value"`` lines above the first table, as ``ccc config set`` writes
    them; a value with a backslash counts as unclear.
    """
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.lstrip("[ ")[:1].isalpha():
            break
        name, equals, value = line.partition("=")
        value = value.strip()
        if not equals or name.strip() != key or value[:1] not in ('"', "'"):
            continue
        inner, closed, rest = value[1:].partition(value[0])
        if not closed or "\\" in inner or rest.strip()[:1] not in ("", "#"):
            break
        return os.path.expanduser(inner.strip())
    return ""


def form(line: str) -> tuple[str, dict[str, str]]:
    """``(command, {option: kind})`` of one list line; ValueError says why it is refused."""
    verb, *names = line.split()
    if verb in WRITING:
        for whole in WRITING[verb].split("|"):
            parts = whole.split()
            must = {part for part in parts if part[0] != "["}
            if must <= set(names) <= {part.strip("[]") for part in parts}:
                return verb, {name: VALUES.get(name, "") for name in names}
        raise ValueError(f"not a whole form of {verb}, which writes")
    if verb not in READING:
        raise ValueError(f"{verb} is no command that may be passed on")
    kinds = {}
    for option in READING[verb].split():
        name, equals, more = option.partition("=")
        kinds[name] = equals + more
    for name in names:
        if name not in kinds:
            raise ValueError(f"{verb} {name} is not among the reading options")
    if verb == "inspect" and not {"-N", "--no-llm"} & set(names):
        raise ValueError("inspect without -N asks a model")
    return verb, {name: kinds[name] for name in names}


def fits(wanted: tuple[str, dict[str, str]], args: list[str]) -> bool:
    """Whether the call *args* has exactly the command and the options of the form *wanted*."""
    verb, kinds = wanted
    if args[0] != verb:
        return False
    words = [name for name in kinds if name[0] != "-"]
    seen = set()
    rest = iter(args[1:])
    for arg in rest:
        if arg[:1] != "-":
            if not arg or not words:
                return False
            seen.add(words.pop())
            continue
        name, equals, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        kind = kinds.get(name)
        if kind is None or (name in seen and kind != "=*"):
            return False
        seen.add(name)
        if equals and (not kind or verb in WRITING):
            return False
        if not kind:
            continue
        if not equals:
            value = next(rest, "")
        allowed = kind[1:].split("|") if "|" in kind else [value]
        if not value or value.startswith("-") or value not in allowed:
            return False
    return seen == set(kinds)


def run(args: list[str], text: str) -> None:
    """Become the other program when the call *args* is on the list; else return.

    *text* is config.toml. Nothing was read from the input or printed when this returns.
    """
    if not args or (args[0] not in READING and args[0] not in WRITING):
        return
    program, listed = setting(text, PROGRAM_KEY), setting(text, LIST_KEY)
    if not os.path.isabs(program) or not os.path.isabs(listed) or _off(listed):
        return
    for line in _lines(listed):
        try:
            hit = fits(form(line), args)
        except ValueError:
            continue  # refused: this line passes nothing on
        if hit:
            _become(program, args)
            return


def _off(listed: str) -> bool:
    """The switch: a file ``off`` beside the list."""
    return os.path.lexists(os.path.join(os.path.dirname(listed), "off"))


def _lines(listed: str) -> list[str]:
    """The forms of the list as written, without blank and comment lines."""
    with open(listed, encoding="utf-8") as handle:
        lines = [line.strip() for line in handle]
    return [line for line in lines if line and not line.startswith("#")]


def _become(program: str, args: list[str]) -> None:
    """Replace this process by *program*; returns only when it did not start."""
    import signal  # pylint: disable=import-outside-toplevel  # only a call passed on pays for it

    # Python ignores these two and a new program would inherit that: give it the usual.
    ignored = [
        number
        for number in (signal.SIGPIPE, signal.SIGXFSZ)
        if signal.getsignal(number) == signal.SIG_IGN
    ]
    for number in ignored:
        signal.signal(number, signal.SIG_DFL)
    try:
        os.execve(program, [program, *args], {**os.environ, STOP_ENV: "1"})
    except OSError:
        pass  # missing, damaged or not executable: the caller answers
    finally:
        for number in ignored:
            signal.signal(number, signal.SIG_IGN)


def main(argv: list[str] | None = None) -> int:
    """Print what would be passed on; exit 1 when a line of the list is refused."""
    import argparse  # pylint: disable=import-outside-toplevel

    from . import config  # pylint: disable=import-outside-toplevel

    argparse.ArgumentParser(
        description="Show which calls ccc passes on to another program, and refused list lines."
    ).parse_args(argv)
    path = config.app_home() / "config.toml"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    program, listed = setting(text, PROGRAM_KEY), setting(text, LIST_KEY)
    if not os.path.isabs(program) or not os.path.isabs(listed):
        print(f"off: {PROGRAM_KEY} and {LIST_KEY} in config.toml must both be full paths")
        return 0
    print(f"program: {program}{'' if os.access(program, os.X_OK) else ' (cannot be started)'}")
    print(f"list: {listed}{' (switched off by the file off beside it)' if _off(listed) else ''}")
    refused = 0
    for line in _lines(listed) if os.path.exists(listed) else []:
        try:
            form(line)
            print(f"passed on: {line}")
        except ValueError as exc:
            refused += 1
            print(f"refused: {line} ({exc})")
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
