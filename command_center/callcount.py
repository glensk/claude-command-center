#!/usr/bin/env python3
"""Count the starts of ``ccc``: one JSON line per call, names only, never a value.

``entrypoint.main`` calls :func:`start` before it runs a command and :func:`finish` after it.
The line goes to ``<app home>/calls/<YYYY-MM-DD>.jsonl`` (mode 0600, this machine only):

* ``t`` start (epoch seconds), ``v`` command, ``e`` its second word (the hook event, or the
  step of ``continue-session``, ``config`` and ``tag``), ``o`` names of the options;
* ``k`` kind of caller: ``hook``, ``agent``, ``launchd``, ``shell`` or ``program``; ``by``
  name of the calling program (of the script, when an interpreter runs one);
* ``ms`` duration from :func:`start` on (without the start of Python), ``cpu`` processor time
  of the whole process and ``sub`` of its finished children, in milliseconds.

Words are written only when they stand in the lists below; anything else becomes ``?``, so a
prompt, a path or a mistyped secret cannot reach the file. Commands that replace their process
or stay open (:data:`AT_START`) are written at their start, without the three times. A call
killed by a signal leaves no line.

Every failure is swallowed: a count never changes a call. No lock, no child process, no
``ctypes`` import (it costs four times as much as all of this). Files older than
:data:`KEEP_DAYS` days go when a day's first line is written. ``CCC_NO_COUNT=1`` switches it off.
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
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

KEEP_DAYS = 14
DIR_NAME = "calls"

VERBS = frozenset(
    """ls llm-routing aim statusline set-aim set-aim-eta score-aim short-aim copilot-usage
    restart-tui claude-usage codex-usage record-run ledger-relabel check-drift assess-aim
    ack-drift aim-history show strip-aim-runs restamp-aims thread-backfill thread-reconcile
    thread-seed handoff lock-release locks quiesce subgoal-history set-next set-blocked
    set-deadline set-donecheck subgoals check subgoal-check todos mark-done close-now
    continue-session switch-account switch-now codex-switch codex-switch-now codex-switch-exec
    switch-on-limit keep toggle-idle resume park new-job thread-accept thread-handback
    thread-register config edit-job new-prompt start-job fire-attached fire-await claim-fire
    open-job terminal-probe done-job delete-job restore-job archive focus-job resume-job
    unlaunch jobs job-account quota rm prune sync-future hook await install-hooks
    install-statusline doctor install-commands install-shell obsidian-setup init daemon
    resume-halted autoprogress tab-symbol mem-token peek panel-server jump snapshot
    restore-snapshot reboot-park prepare-restart reboot-resume update-window
    install-update-window demo tui serve tag sessions name inspect send answer close lineage
    delivery events draft-check sent input-ledger user-aims headless""".split()
)
SECOND_WORDS = {
    "hook": "session-start user-prompt session-end pre-compact subagent-start subagent-stop"
    " stop-failure pre-tool-use post-tool-use stop release-locks",
    "continue-session": "state template drain start accept status abort launch collect facts"
    " lean-check",
    "config": "set unset",
    "tag": "list add type",
}
OPTIONS = frozenset(
    """--account --adaptive --after --aim --all --allow-burst --apply --arm --armed-at --at-reset
    --auto --await-idle --background --batch --best --bound --buffer --by --by-hand --cancel
    --cancel-prompt --capped --capture-usage --chain --clean --clear --clear-deadline
    --clear-depends-on --clear-no-codex --clear-prompt --clear-start-date --clear-when
    --clipboard --close --cmd --codex --color --config-dir --continue-if-interrupted --credit
    --cwd --cycles --days --db --deadline --depends-on --detach --diagnose --dir --disarm --done
    --drain --dry-run --editor --end --executor --facts-only --file --fingerprint --fire-window
    --first --force --foreground --format --freeze --fresh --from --gate --generation --get
    --gone --grab --halt-id --handoff-transfer --handoff-written --headless --heal --help --hold
    --hold-token --hook-pid --host --id --idempotency-key --input --install --install-plugins
    --interval --item --iterm --iterm-only --job-type --json --key --label --last --later
    --launch-profile --lean-start --lease-generation --limit --list --loop --ls --manifest
    --mark --markdown --merge --message --min-age --minimal --model --new-job --next-from
    --no-alerts --no-auto --no-badges --no-bars --no-codex --no-continue --no-grant --no-launch
    --no-llm --no-progress --no-reap --no-summary --no-toggle --no-wrapper --now
    --observed-only --off --on --once --only --only-unsent --op --open --open-sources --orphan
    --out --outside --overseer --palette --pane --phase --pick --pid --planned-break --plist
    --port --print --print-glyph --probe --prompt --prompt-file --provider --purge --purpose
    --quiet --rc --read --reason --recent --refresh --relay-record --release --release-gone
    --repo --report --reset --restart --retry --retry-after --revert --root --run --save --scope
    --session --session-id --shell --slack-dm --smoke --source --source-dir --source-gone
    --staff-agent --stagger --start --start-date --start-line --stats --status --status-color
    --stop --store --sync --target --this-terminal --thread --thread-from --thread-join
    --timeout --tmux-pane --token --tp-db --transcript --tty --uncheck --undo --uninstall
    --until --vault-root --verbose --version --visible-tab --wait --watch --when --wide --window
    --wrapper-name --write --yes --zoho""".split()
) | {f"-{letter}" for letter in "ABCDEFGHIJKLMNOPRSTUVWXabcdefghijklmnopqrstuvwxyz"}

#: Replaced by another program, or open for hours: no line would be written at their end.
AT_START = frozenset(
    """tui demo serve panel-server start-job resume fire-attached fire-await codex-switch-exec
    continue-session/start""".split()
)

_INTERPRETERS = frozenset("python node bash zsh sh dash ruby perl bun".split())
#: Python's flags without a value: the script's name may follow them. Other interpreters
#: read code or values after the same letters (``perl -E``, ``bash -s``).
_PYTHON_FLAGS = frozenset("-I -u -B -E -s -S -P -O".split())


class Call:  # pylint: disable=too-few-public-methods  # one call between start and finish
    """The line of one call, without its times, and the clock at its start."""

    def __init__(self, home: str, fields: str) -> None:
        self.home, self.fields = home, fields
        self.wall, self.clock = time.time(), time.perf_counter()
        self.written = False


def start(args: list[str], app_home: Callable[[], str]) -> Call | None:
    """Note the call *args*; None when nothing is to be counted."""
    try:
        if os.environ.get("CCC_NO_COUNT") == "1":
            return None
        home = app_home()
        if not os.path.isdir(home):  # never the first thing to create ccc's own folder
            return None
        verb, word, options = names(args)
        fields = f'"v":"{verb}"'
        if word:
            fields += f',"e":"{word}"'
        fields += ',"o":[' + ",".join(f'"{name}"' for name in options) + "]"
        call = Call(home, f'{fields},"k":"{_kind(verb)}","by":"{_parent()}"')
        if not verb or verb in AT_START or f"{verb}/{word}" in AT_START:
            call.written = True
            _append(call, "")
        return call
    except Exception:  # pylint: disable=broad-exception-caught  # a count never fails a call
        return None


def finish(call: Call | None) -> None:
    """Write the line of *call* with its times, unless :func:`start` already wrote it."""
    if call is None or call.written:
        return
    try:
        import resource

        kids = resource.getrusage(resource.RUSAGE_CHILDREN)
        _append(
            call,
            f',"ms":{(time.perf_counter() - call.clock) * 1000:.1f}'
            f',"cpu":{time.process_time() * 1000:.1f}'
            f',"sub":{(kids.ru_utime + kids.ru_stime) * 1000:.1f}',
        )
    except Exception:  # pylint: disable=broad-exception-caught  # a count never fails a call
        pass


def names(args: list[str]) -> tuple[str, str, list[str]]:
    """``(command, second word, option names)`` of *args*: listed words only, ``?`` for others."""
    verb = ""
    rest = args
    if args and not args[0].startswith("-"):
        verb = args[0] if args[0] in VERBS else "?"
        rest = args[1:]
    first = next((arg for arg in rest if not arg.startswith("-")), "")
    word = first if first in SECOND_WORDS.get(verb, "").split() else ""
    found: dict[str, None] = {}
    for arg in rest:
        if arg == "--":
            break
        if len(arg) < 2 or arg[0] != "-":
            continue
        name = arg.split("=", 1)[0]
        if name not in OPTIONS:  # `-sVALUE` and `-jq` count as their first letter
            name = arg[:2] if arg[:2] in OPTIONS else "?"
        found[name] = None
    return verb, word, list(found)


def _kind(verb: str) -> str:
    """What sort of caller started this call."""
    if verb == "hook":
        return "hook"
    if os.environ.get("CLAUDECODE"):
        return "agent"
    service = os.environ.get("XPC_SERVICE_NAME", "0")
    if service not in ("", "0") and not service.startswith("application."):
        return "launchd"
    try:
        return "shell" if os.isatty(0) else "program"
    except OSError:
        return "program"


def program_name(argv: list[str]) -> str:
    """The plain name of the program *argv* runs: no folder, no argument; ``?`` if unclear."""
    name = os.path.basename(argv[0]).lstrip("-") if argv else ""
    interpreter = name.lower().rstrip("0123456789.")
    if interpreter in _INTERPRETERS:
        for arg in argv[1:]:
            if interpreter == "python" and arg in _PYTHON_FLAGS:
                continue
            if not arg.startswith("-"):
                name = os.path.basename(arg)
            break
    plain = name.replace("-", "").replace("_", "").replace(".", "")
    return name if len(name) <= 40 and plain.isascii() and plain.isalnum() else "?"


def _parent() -> str:
    """The name of the program that started this process."""
    pid = os.getppid()
    if pid == 1:
        return "launchd" if sys.platform == "darwin" else "init"
    try:
        if sys.platform == "darwin":
            return program_name(_mac_argv(pid))
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return program_name(fh.read().decode("utf-8", "replace").split("\0")[:-1])
    except Exception:  # pylint: disable=broad-exception-caught  # the line goes without a name
        return "?"


def _mac_argv(pid: int) -> list[str]:
    """The command line of *pid* (``sysctl KERN_PROCARGS2``), from ``_ctypes`` alone."""
    import _ctypes

    class Int(_ctypes._SimpleCData):
        _type_ = "i"

    class Size(_ctypes._SimpleCData):
        _type_ = "L"

    class Char(_ctypes._SimpleCData):
        _type_ = "c"

    class Function(_ctypes.CFuncPtr):
        _flags_ = _ctypes.FUNCFLAG_CDECL
        _restype_ = Int

    sysctl = Function(_ctypes.dlsym(_ctypes.dlopen(None, 0), "sysctl"))  # type: ignore[arg-type]
    mib = (Int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = Size(0)
    if sysctl(mib, Int(3), None, _ctypes.byref(size), None, Size(0)) or size.value > 1 << 21:
        return []
    buf = (Char * size.value)()
    if sysctl(mib, Int(3), buf, _ctypes.byref(size), None, Size(0)):
        return []
    raw = bytes(buf)[: size.value]
    argc = int.from_bytes(raw[:4], sys.byteorder)
    # argc, the executable's path, padding, then the arguments (and, unused, the environment)
    arguments = raw[4:].partition(b"\0")[2].lstrip(b"\0")
    return [arg.decode("utf-8", "replace") for arg in arguments.split(b"\0", argc)[:argc]]


def _append(call: Call, times: str) -> None:
    """One ``write`` of the whole line to the day's file, which is made when it is missing."""
    folder = os.path.join(call.home, DIR_NAME)
    path = os.path.join(folder, time.strftime("%Y-%m-%d", time.localtime(call.wall)) + ".jsonl")
    flags = os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        fd = os.open(path, flags | os.O_CREAT, 0o600)
        _prune(folder, call.wall)
    try:
        os.write(fd, f'{{"t":{call.wall:.3f},{call.fields}{times}}}\n'.encode())
    finally:
        os.close(fd)


def _prune(folder: str, now: float) -> None:
    """Remove the day files older than :data:`KEEP_DAYS` days; nothing else in *folder*."""
    oldest = time.strftime("%Y-%m-%d", time.localtime(now - KEEP_DAYS * 86400))
    for name in os.listdir(folder):
        day, ext = os.path.splitext(name)
        if ext == ".jsonl" and day.replace("-", "").isdigit() and len(day) == 10 and day < oldest:
            try:
                os.unlink(os.path.join(folder, name))
            except FileNotFoundError:
                pass  # another call was faster
