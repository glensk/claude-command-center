#!/usr/bin/env python3
"""Merge ccc's hook + statusline wiring into ``$CLAUDE_HOME/settings.json``.

Two installers share this module:

* :func:`install_hooks` owns a fixed set of Claude Code hook entries (``<ccc> hook
  <event>``). It is **idempotent** (a ccc-owned entry is recognised by its command
  invoking the ``ccc`` binary with ``hook <known-event>``; a rerun replaces ccc's own
  entries in place and never duplicates or touches foreign hooks) and reversible
  (``uninstall`` strips only ccc-owned entries). A line that does something first and
  ends with that call for its own event is left as it is. Because foreign entries are preserved,
  it **refuses** to install next to a foreign hook that spawns ``ccc hook`` itself (a
  forwarder script) — that would run every one of ccc's hooks twice per event.
* :func:`install_statusline` sets ccc's status-line command, or — when a foreign
  statusLine already exists — generates a **chain script** that runs the original first
  and appends ccc's rows.

Both write **symlink-safely** (``settings.json`` is often a stow-managed symlink): the
real target behind the symlink is rewritten atomically (temp + ``os.replace``), never
the link itself. Every write is preceded by a timestamped backup, and ``--dry-run``
prints a unified diff without touching anything. A ``settings.json`` that is declared
read-only (it resolves into the Nix store, or the file or its directory is not writable)
is refused before ANY write — no backup, no chain script, no settings write — with exit 1;
``--dry-run`` still previews the change for porting into the declaration.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


import copy
import difflib
import json
import os
import re
import shlex
import shutil
import sys
import time
from collections import Counter
from pathlib import Path

from . import config
from .hookroutes import foreign_hook_routes
from .hookspec import ALL_HOOK_ARGS, HOOK_SPEC

# HOOK_SPEC / ALL_HOOK_ARGS live in the import-cheap :mod:`command_center.hookspec` (the
# CLI reads the event names on every spawn and must not import this module for them), and
# are re-exported here because ``install.HOOK_SPEC`` / ``install.ALL_HOOK_ARGS`` are the
# addresses the installer, doctor and the tests use (both are read below).

# The valid hook events (the second token after ``ccc hook``), used to recognise
# ccc-owned entries on a rerun / uninstall / doctor scan — derived from HOOK_SPEC so
# there is one source of truth.
_HOOK_EVENTS: frozenset[str] = frozenset(ALL_HOOK_ARGS)

STATUSLINE_CHAIN_NAME = "statusline-chain.sh"


# --------------------------------------------------------------------------- #
# settings.json I/O (shared, symlink-safe)
# --------------------------------------------------------------------------- #
def settings_path() -> Path:
    """Path to Claude Code's ``settings.json`` (honours ``CLAUDE_HOME``)."""
    return config.claude_home() / "settings.json"


#: A ``settings.json`` resolving under this prefix is a Nix store file: immutable.
NIX_STORE = "/nix/store/"


def settings_write_refusal(path: Path) -> str | None:
    """Why ``settings.json`` at *path* must not be written, or ``None`` when it may be.

    Refused when the path resolves into the Nix store, when the real file exists and is
    not writable, or when its directory is not writable (the write is a temp file +
    rename there). Checked BEFORE any write — the settings backup, the statusline chain
    script and the settings write itself — so a declared read-only file is never touched.
    """
    try:
        target = path.resolve()
    except OSError as exc:
        return f"cannot resolve {path}: {exc}"
    if str(target).startswith(NIX_STORE):
        return f"{path} resolves into the Nix store ({target})"
    if target.exists() and not os.access(target, os.W_OK):
        return f"{path} is not writable ({target})"
    if not os.access(target.parent, os.W_OK):
        return f"the directory of {path} is not writable ({target.parent})"
    return None


def _print_write_refusal(label: str, reason: str) -> None:
    print(
        f"ccc {label}: refused — {reason}; nothing written. settings.json is declared "
        "read-only: preview the change with --dry-run, then make it in the file's "
        "declaration (the source your config manager builds it from).",
        file=sys.stderr,
    )


def load_settings(path: Path | None = None) -> dict:
    """Parse ``settings.json`` into a dict (empty dict when missing / invalid)."""
    path = path or settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def ccc_binary() -> str:
    """Absolute ``ccc`` invocation for generated commands (which → argv[0] → ``ccc``)."""
    return shutil.which("ccc") or (sys.argv[0] if sys.argv and sys.argv[0] else "ccc")


def _render(settings: dict) -> str:
    """Serialise settings to the on-disk JSON form (2-space indent, trailing newline)."""
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def _utc_stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime())


def backup_settings(path: Path) -> Path | None:
    """Copy the current ``settings.json`` to a timestamped sibling backup.

    Reads THROUGH any symlink (the real content) but writes the backup next to the
    logical path (``$CLAUDE_HOME``), so backups never land inside a dotfiles source
    tree. Returns the backup path, or ``None`` when there is nothing to back up.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    backup = path.with_name(f"{path.name}.ccc-backup-{_utc_stamp()}")
    try:
        backup.write_text(text, encoding="utf-8")
    except OSError:
        return None
    return backup


def _write_through(path: Path, text: str) -> None:
    """Atomically write *text* to *path*, following (never replacing) a symlink."""
    path.parent.mkdir(parents=True, exist_ok=True)
    target = path.resolve()  # real file behind any symlink chain
    tmp = target.with_name(f".{target.name}.ccc-tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)  # atomic; the symlink at `path` still points here
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _print_diff(path: Path, old_text: str, new_text: str) -> None:
    diff = difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"{path} (current)",
        tofile=f"{path} (proposed)",
    )
    sys.stdout.writelines(diff)


# --------------------------------------------------------------------------- #
# hook wiring
# --------------------------------------------------------------------------- #
def _ccc_hook_arg(command: str) -> str | None:
    """Return the ccc hook-arg for a ccc-owned hook command, else ``None``.

    A command is ccc-owned iff it invokes the ``ccc`` binary (by that basename) with
    ``hook <known-event>`` — robust to the ccc path changing between installs.
    """
    parts = command.split()
    for i in range(1, len(parts) - 1):
        if parts[i] == "hook" and parts[i + 1] in _HOOK_EVENTS:
            binref = parts[i - 1]
            if binref == "ccc" or Path(binref).name == "ccc":
                return parts[i + 1]
    return None


# A shell redirect word: an optional fd (``2``) or ``&``, the operator, then an optional
# ATTACHED operand (``>/dev/null``, ``2>&1``, ``&>log``). An optional leading backslash
# covers the escaped ``\<`` a Bash-tool shell's argv carries.
_REDIRECT_RE = re.compile(r"^\\?(?:\d+|&)?(?:>>|>&|>\||<>|<<<|<<|<&|>|<)(.*)$")
# Quoting/grouping characters stripped before a word is classified (the token scan's set).
_WORD_TRIM = "\"'`()[]{},"


def drop_redirects(words: list[str]) -> list[str]:
    """*words* without shell redirect operators and their operands, attached or separated.

    ``cmd >/dev/null``, ``cmd > /dev/null``, ``cmd < /dev/null``, ``cmd 2>/dev/null``,
    ``cmd 2>&1`` and ``cmd &>log`` all come back as ``["cmd"]``: a redirect target is
    never a hook's path, so neither a match token nor a display name may come from it
    (``/dev/null`` would otherwise read as a hook named ``null`` and match every process
    that discards its stdin).
    """
    kept: list[str] = []
    skip_next = False
    for word in words:
        if skip_next:
            skip_next = False
            continue
        match = _REDIRECT_RE.match(word.strip(_WORD_TRIM))
        if match is None:
            kept.append(word)
        elif not match.group(1):
            skip_next = True  # a bare operator: its operand is the next word
    return kept


# Claude Code's stdin-watcher wrapper around its own hardened git calls, as `ps` shows it:
# `/bin/sh -c <this script> sh <git> …` (the `sh` is the script's `$0`, then `"$@"` runs).
_GIT_WATCHER_SCRIPT = (
    'exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & '
    "stopper=$!; wait $watcher; kill $stopper"
).split()
# Git global options whose operand is the NEXT word (the `--opt=value` form is one word).
_GIT_OPTIONS_WITH_OPERAND = frozenset(
    {"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--attr-source"}
)
# A git subcommand (or alias) word: anything else in the option region is a word of a
# multi-word option operand, which `ps`'s space-joined argv splits apart.
_GIT_SUBCOMMAND_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# A config key that configures git hooks: `hook.<name>.<key>` or `core.hooksPath`
# (section and key are case-insensitive in git; the subsection may hold dots).
_GIT_HOOK_KEY_RE = re.compile(r"^(?:hook\..+\.[^.]+|core\.hookspath)$", re.IGNORECASE)


def _basename(word: str) -> str:
    return word.strip(_WORD_TRIM).rsplit("/", 1)[-1]


def git_executable_index(words: list[str]) -> int | None:
    """Index of the git executable word when *words* is a RECOGNIZED git invocation.

    Two shapes only: argv[0] itself has basename ``git``, or argv is Claude Code's
    stdin-watcher wrapper (``/bin/sh -c exec 3<&0; "$@" & … kill $stopper sh <git> …``)
    whose ``"$@"`` program has basename ``git``. Anything else — a shell or a hook that
    merely carries ``git`` words as arguments — is ``None``.
    """
    if not words:
        return None
    if _basename(words[0]) == "git":
        return 0
    # `/bin/sh -c <watcher script> sh <git> …`: argv[0], `-c`, the script words, `$0`.
    git_at = len(_GIT_WATCHER_SCRIPT) + 3
    prefix = ["sh", "-c", *_GIT_WATCHER_SCRIPT, "sh"]
    if len(words) > git_at and [_basename(words[0]), *words[1:git_at]] == prefix:
        return git_at if _basename(words[git_at]) == "git" else None
    return None


def _shell_state(word: str, depth: int, quote: str) -> tuple[int, str, bool]:
    """Fold *word* into a running ``(brace/paren depth, open quote)`` shell-text state.

    The third value says the fragment goes on after *word* (an open group or quote, or a
    word ending in a ``;``/``&&``/``|`` separator): the next word is still operand text.
    """
    for char in word:
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char in "{(":
            depth += 1
        elif char in "})" and depth > 0:
            depth -= 1
    goes_on = bool(depth or quote) or word.endswith((";", "&&", "||", "|"))
    return depth, quote, goes_on


def _is_git_hook_assignment(operand: str) -> bool:
    """True for a complete ``<hook key>=<value>`` operand (:data:`_GIT_HOOK_KEY_RE`)."""
    key, sep, _value = operand.partition("=")
    return bool(sep) and _GIT_HOOK_KEY_RE.match(key) is not None


def git_hook_config_mask(words: list[str]) -> list[str]:
    """*words* without the git HOOK-config option pairs of a recognized git invocation.

    Claude Code's hardened git calls disable every hook on the command line (``-c
    hook.pre-commit.enabled=false`` … ``-c core.hooksPath=/dev/null``), so the word
    ``hook`` (and a ``/dev/null`` path) sits in the argv of a process that runs no hook at
    all — a long-lived ``git fsmonitor--daemon`` then read as a Stop hook forever.

    Only on a row :func:`git_executable_index` recognizes, and only between the git
    executable word and the git subcommand, this drops complete ``-c <key>=<value>``
    pairs and ``--config-env=<key>=<env>`` / ``--config-env <key>=<env>`` words whose key
    is ``hook.<name>.<key>`` or ``core.hooksPath`` (case-insensitive). Everything else is
    kept verbatim: bare assignments, words after ``--`` or after the subcommand, the words
    of a multi-word operand (``core.alternateRefsCommand=f() { git …; }; f`` — ``ps`` joins
    argv with spaces), and every word of a row that is not a recognized git invocation.
    """
    start = git_executable_index(words)
    if start is None:
        return list(words)
    kept = list(words[: start + 1])
    depth, quote, goes_on = 0, "", False
    index = start + 1
    while index < len(words):
        word = words[index]
        if goes_on:  # still inside a multi-word operand: plain text, never masked
            depth, quote, goes_on = _shell_state(word, depth, quote)
            kept.append(word)
            index += 1
            continue
        if word == "--":
            break
        if word in ("-c", "--config-env") and index + 1 < len(words):
            operand = words[index + 1]
            if not _is_git_hook_assignment(operand):
                kept += [word, operand]
            depth, quote, goes_on = _shell_state(operand, depth, quote)
            index += 2
            continue
        if word.startswith("--config-env="):
            if not _is_git_hook_assignment(word.removeprefix("--config-env=")):
                kept.append(word)
            index += 1
            continue
        if word in _GIT_OPTIONS_WITH_OPERAND and index + 1 < len(words):
            operand = words[index + 1]
            kept += [word, operand]
            depth, quote, goes_on = _shell_state(operand, depth, quote)
            index += 2
            continue
        if word.startswith("-"):
            kept.append(word)
            index += 1
            continue
        if _GIT_SUBCOMMAND_RE.match(word) is None:  # a stray word of a multi-word operand
            depth, quote, goes_on = _shell_state(word, depth, quote)
            kept.append(word)
            index += 1
            continue
        break  # the git subcommand: it and everything after it stay
    return kept + list(words[index:])


def _name_candidate(word: str) -> str:
    """The part of *word* a hook name may come from: an assignment's value, quotes trimmed."""
    word = word.strip(_WORD_TRIM)
    if "=" in word:
        word = word.split("=", 1)[1].strip(_WORD_TRIM)
    return word


def hook_command_name(command: str) -> str:
    """A short, human name for a hook *command* — what a report or a refusal can print.

    The basename of the LAST path-looking word, which for the common wrapper shapes
    (``/bin/zsh /…/run-stop-hook.sh``, ``node /…/hook.mjs``) names the hook rather than its
    interpreter; argv[0]'s basename when no word looks like a path, and the stripped
    command itself when there is no word at all. Redirect operators and their operands
    (:func:`drop_redirects`) are never candidates, so ``… < /dev/null`` is never ``null``;
    a command made of redirects only has no name (``""``). A recognized git invocation
    (:func:`git_executable_index`) is named ``git``, and no candidate whose (assignment)
    value is exactly ``/dev/null`` ever names a command (``core.hooksPath=/dev/null``,
    ``'/dev/null'``), so a real hook beside such a word keeps its own name.
    """
    words = command.split()
    if not words:
        return command.strip()
    git_index = git_executable_index(words)
    if git_index is not None:
        return _basename(words[git_index])
    words = drop_redirects(words)
    candidates = [word for word in words if _name_candidate(word) != "/dev/null"]
    if not candidates:
        return ""
    paths = [word for word in candidates if "/" in _name_candidate(word)]
    return (paths[-1] if paths else candidates[0]).rsplit("/", 1)[-1]


def _is_ccc_hook_command(command: str) -> bool:
    return _ccc_hook_arg(command) is not None


def hook_entry_details(
    settings: dict, event: str | None = None
) -> list[tuple[str, str | None, str, int | None, str]]:
    """Every hook entry as ``(event key, matcher or None, command, timeout, type)``.

    The SINGLE walk of the wiring — :func:`hook_entries` is the 3-tuple view of it, so
    there is still exactly one traversal to keep tolerant of the malformed shapes a
    hand-edited settings.json can hold. ``timeout`` is the entry's declared seconds, or
    ``None`` when it declares none (Claude Code then applies its own default — see
    ``doctor.CLAUDE_HOOK_DEFAULT_TIMEOUT_SEC``); ``type`` is the entry's ``"type"`` string
    (``""`` when absent), which tells an evaluable ``command`` entry from one whose
    behaviour ccc cannot read.
    """
    entries: list[tuple[str, str | None, str, int | None, str]] = []
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return entries
    for key, groups in hooks.items():
        if not isinstance(groups, list) or (event is not None and key != event):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            raw_matcher = group.get("matcher")
            matcher = raw_matcher if isinstance(raw_matcher, str) and raw_matcher else None
            for entry in group.get("hooks", []) or []:
                if not isinstance(entry, dict):
                    continue
                raw_timeout = entry.get("timeout")
                timeout = (
                    int(raw_timeout)
                    if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool)
                    else None
                )
                entries.append(
                    (
                        str(key),
                        matcher,
                        str(entry.get("command", "")),
                        timeout,
                        str(entry.get("type", "") or ""),
                    )
                )
    return entries


def hook_entries(settings: dict, event: str | None = None) -> list[tuple[str, str | None, str]]:
    """Every hook entry in *settings* as ``(event key, matcher or None, command)``.

    Wiring order, ccc's entries and foreign ones alike; with *event* set, only that
    settings-event key. Tolerates any malformed shape a hand-edited settings.json can
    hold; the view of :func:`hook_entry_details` (the one walk) every reader here and in
    doctor goes through — the triple is exactly :data:`HOOK_SPEC`'s shape, so a wiring can
    be compared against the spec.
    """
    return [
        (key, matcher, command)
        for key, matcher, command, _timeout, _type in hook_entry_details(settings, event)
    ]


def hook_commands(settings: dict, event: str | None = None) -> list[str]:
    """Every hook command in *settings* — ccc's and foreign — in wiring order.

    With *event* set, only that settings-event key's commands. Callers that also need an
    entry's declared timeout or type (doctor's Stop-hook timeout coverage) read
    :func:`hook_entry_details` instead.
    """
    return [command for _event, _matcher, command in hook_entries(settings, event)]


def installed_hook_events(settings: dict) -> set[str]:
    """The set of ccc hook-args currently wired in *settings* (for doctor)."""
    found: set[str] = set()
    for command in hook_commands(settings):
        arg = _ccc_hook_arg(command)
        if arg:
            found.add(arg)
    return found


def installed_hook_wiring(settings: dict) -> Counter[tuple[str, str | None, str]]:
    """ccc's wiring in *settings*, counted by ``(event key, matcher, ccc hook-arg)``.

    The exact-multiplicity counterpart of :func:`installed_hook_events` (a set, kept as
    is for compatibility): compared with ``Counter(HOOK_SPEC)`` it tells a half install
    from a double one, which a set cannot — two identical ``ccc hook stop`` entries look
    perfectly healthy in a set, while Claude Code runs both.
    """
    counts: Counter[tuple[str, str | None, str]] = Counter()
    for event, matcher, command in hook_entries(settings):
        arg = _ccc_hook_arg(command)
        if arg:
            counts[(event, matcher, arg)] += 1
    return counts


def _guarded_hook_arg(command: str) -> str | None:
    """The hook-arg of a line that does something first and ENDS with ``…ccc hook <event>``.

    ``None`` for the plain three words, for a line ending in anything else, and for one
    whose ending sits behind a ``#``.
    """
    words = command.split()
    if len(words) <= 3 or any(word.startswith("#") for word in words[:-2]):
        return None
    binref, verb, arg = words[-3:]
    if verb != "hook" or arg not in _HOOK_EVENTS or Path(binref).name != "ccc":
        return None
    return arg


def _strip_ccc_hooks(settings: dict, *, keep_guarded: bool) -> set[tuple[str, str | None, str]]:
    """Remove ccc-owned hook entries and the groups this empties; return the kept slots.

    With *keep_guarded*, a guarded line (:func:`_guarded_hook_arg`) wired where
    :data:`HOOK_SPEC` has its event stays, one per slot. An emptied event keeps its
    (empty) list, so that a refill does not move its key.
    """
    kept_slots: set[tuple[str, str | None, str]] = set()
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return kept_slots
    for event in list(hooks.keys()):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        new_groups: list = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                new_groups.append(group)
                continue
            entries = group["hooks"]
            kept = []
            for entry in entries:
                command = str(entry.get("command", "")) if isinstance(entry, dict) else ""
                if not _is_ccc_hook_command(command):
                    kept.append(entry)
                    continue
                arg = _guarded_hook_arg(command) if keep_guarded else None
                slot = (event, group.get("matcher") or None, arg or "")
                if slot in HOOK_SPEC and slot not in kept_slots:
                    kept_slots.add(slot)
                    kept.append(entry)
            if len(kept) == len(entries):
                new_groups.append(group)  # untouched foreign group
            elif kept:
                new_groups.append({**group, "hooks": kept})  # foreign hooks survive
            # else: group was ccc-only → drop it
        hooks[event] = new_groups
    return kept_slots


def _insert_ccc_hooks(settings: dict, ccc: str, kept: set[tuple[str, str | None, str]]) -> None:
    """Add ccc's own hook groups, one per :data:`HOOK_SPEC` entry not in *kept*.

    A group goes last, but before a kept line that :data:`HOOK_SPEC` has after it.
    """
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):  # defensive: a malformed foreign value
        hooks = settings["hooks"] = {}
    for index, (event, matcher, arg) in enumerate(HOOK_SPEC):
        if (event, matcher, arg) in kept:
            continue
        entry = {"type": "command", "command": f"{ccc} hook {arg}"}
        group = {"matcher": matcher, "hooks": [entry]} if matcher else {"hooks": [entry]}
        groups = hooks.setdefault(event, [])
        later = {a for e, _m, a in HOOK_SPEC[index + 1 :] if e == event}
        position = next(
            (n for n, g in enumerate(groups) if _group_hook_args(g) & later), len(groups)
        )
        groups.insert(position, group)


def _group_hook_args(group: object) -> set[str]:
    """The ccc hook-args wired in one settings *group*."""
    entries = group.get("hooks") if isinstance(group, dict) else None
    if not isinstance(entries, list):
        return set()
    args = (_ccc_hook_arg(str(e.get("command", ""))) for e in entries if isinstance(e, dict))
    return {arg for arg in args if arg}


def build_hooks_settings(settings: dict, ccc: str, *, uninstall: bool) -> dict:
    """Return a copy of *settings* with ccc's hooks re-installed (or stripped)."""
    result = copy.deepcopy(settings)
    kept = _strip_ccc_hooks(result, keep_guarded=not uninstall)
    if not uninstall:
        _insert_ccc_hooks(result, ccc, kept)
    hooks = result.get("hooks")
    if isinstance(hooks, dict):
        for event in [event for event, groups in hooks.items() if groups == []]:
            del hooks[event]
    return result


def install_hooks(*, dry_run: bool = False, uninstall: bool = False, force: bool = False) -> int:
    """Merge (or remove) ccc's hook wiring in ``settings.json``. Returns an exit code.

    **Refuses** (exit 1, nothing written or backed up, ``--dry-run`` included) when a
    FOREIGN hook entry already spawns ``ccc hook`` itself — a hand-wired forwarder
    script. Foreign hooks are preserved by contract, so installing next to one wires
    every event it carries twice and each ccc hook runs twice per event; the only
    correct outcomes are removing it or *knowingly* keeping it (``force``). An
    unresolvable foreign command never refuses, and ``uninstall`` never does either: it
    only takes ccc's own entries out.
    """
    path = settings_path()
    settings = load_settings(path)
    if not uninstall:
        offenders, _unresolved = foreign_hook_routes(hook_commands(settings), _is_ccc_hook_command)
        if offenders:
            names = ", ".join(offenders)
            if not force:
                print(
                    f"ccc hooks: refused — forwarder(s) to `ccc hook` already wired: {names}; "
                    "every event they carry would run ccc twice. Remove them, or pass "
                    "-f/--force to install anyway"
                )
                return 1
            print(f"ccc hooks: --force: installing next to {names}")
    ccc = ccc_binary()
    new_settings = build_hooks_settings(settings, ccc, uninstall=uninstall)
    return _apply(path, settings, new_settings, dry_run=dry_run, label="hooks")


def _apply(path: Path, old: dict, new: dict, *, dry_run: bool, label: str) -> int:
    """Diff old→new settings; back up + write unless dry-run or unchanged."""
    old_text = _render(old)
    new_text = _render(new)
    if old_text == new_text:
        print(f"ccc {label}: already up to date (no change)")
        return 0
    _print_diff(path, old_text, new_text)
    if dry_run:
        print(f"\n[dry-run] no changes written ({label})")
        return 0
    refusal = settings_write_refusal(path)
    if refusal:
        _print_write_refusal(label, refusal)
        return 1
    backup = backup_settings(path)
    _write_through(path, new_text)
    if backup:
        print(f"\nbacked up previous settings → {backup}")
    print(f"wrote ccc {label} → {path}")
    return 0


# --------------------------------------------------------------------------- #
# statusline wiring
# --------------------------------------------------------------------------- #
def chain_script_path() -> Path:
    """Path of the generated statusline chain script under the command-center home."""
    return config.app_home() / STATUSLINE_CHAIN_NAME


def _ccc_statusline_command(ccc: str) -> str:
    return f"{ccc} statusline --capture-usage"


def _fresh_statusline(ccc: str) -> dict:
    return {"type": "command", "command": _ccc_statusline_command(ccc)}


def statusline_state(settings: dict) -> str:
    """Classify the current statusLine: ``none`` | ``direct`` | ``chain`` | ``foreign``."""
    sl = settings.get("statusLine")
    if not isinstance(sl, dict):
        return "none"
    cmd = str(sl.get("command", ""))
    if not cmd:
        return "none"
    if STATUSLINE_CHAIN_NAME in cmd or str(chain_script_path()) in cmd:
        return "chain"
    if " statusline --capture-usage" in cmd:
        return "direct"
    return "foreign"


def _render_chain_script(ccc: str, original: dict) -> str:
    """Shell that runs *original*'s command (2s timeout) then appends ccc's rows.

    The original statusLine object is recorded verbatim in a ``ccc-original-statusline``
    comment so ``--uninstall`` can restore it. Falls back to ccc-only output when the
    original fails / times out. shellcheck-clean.
    """
    original_cmd = str(original.get("command", "")) if isinstance(original, dict) else ""
    original_json = json.dumps(original if isinstance(original, dict) else {}, ensure_ascii=False)
    return f"""#!/usr/bin/env bash
# Generated by `ccc install-statusline --chain`. Do NOT edit by hand — rerun the
# command to regenerate. Chains a previously-configured Claude Code statusLine with
# ccc's own rows: the original command runs first (2s timeout), then ccc's rows are
# appended. `ccc install-statusline --uninstall` restores the original recorded below.
#
# ccc-statusline-chain: v1
# ccc-original-statusline: {original_json}
set -u

CCC_BIN={shlex.quote(ccc)}
ORIGINAL_CMD={shlex.quote(original_cmd)}

input="$(cat)"

run_original() {{
  if command -v timeout >/dev/null 2>&1; then
    printf '%s' "$input" | timeout 2 bash -c "$ORIGINAL_CMD"
  elif command -v gtimeout >/dev/null 2>&1; then
    printf '%s' "$input" | gtimeout 2 bash -c "$ORIGINAL_CMD"
  else
    printf '%s' "$input" | bash -c "$ORIGINAL_CMD"
  fi
}}

if [ -n "$ORIGINAL_CMD" ]; then
  run_original || true
fi

printf '%s' "$input" | "$CCC_BIN" statusline --capture-usage 2>/dev/null || true
"""


def _read_recorded_original(path: Path) -> dict | None:
    """Parse the ``ccc-original-statusline`` JSON recorded in a chain script."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        match = re.match(r"#\s*ccc-original-statusline:\s*(.*)$", line)
        if match:
            try:
                data = json.loads(match.group(1))
            except (json.JSONDecodeError, ValueError):
                return None
            return data if isinstance(data, dict) else None
    return None


def _write_script(path: Path, content: str) -> None:
    """Atomically write an executable helper script."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.ccc-tmp-{os.getpid()}")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, 0o755)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _print_foreign_refusal(current: dict, chain_path: Path) -> None:
    cmd = current.get("command", "") if isinstance(current, dict) else current
    print("ccc install-statusline: a statusLine is already configured:")
    print(f"    {cmd}")
    print("Refusing to overwrite it. Options:")
    print("  - ccc install-statusline --chain      keep it and append ccc's rows below it")
    print(f"      (generates {chain_path} and points statusLine at it)")
    print("  - remove/rename it in settings.json yourself, then rerun ccc install-statusline")
    print("  - ccc install-statusline --uninstall  (later) restores your original")


def install_statusline(
    *, chain: bool = False, dry_run: bool = False, uninstall: bool = False
) -> int:
    """Wire (or unwire) ccc's status line. Returns an exit code (1 = refused)."""
    path = settings_path()
    settings = load_settings(path)
    ccc = ccc_binary()
    chain_path = chain_script_path()
    state = statusline_state(settings)
    result = copy.deepcopy(settings)
    script_action: tuple[str, str] | tuple[str] | None = None

    if uninstall:
        if state == "direct":
            result.pop("statusLine", None)
        elif state == "chain":
            original = _read_recorded_original(chain_path)
            if original is not None:
                result["statusLine"] = original
            else:
                result.pop("statusLine", None)
                print(
                    "warning: could not read the recorded original; removed the chained "
                    "statusLine (restore it by hand from a settings.json.ccc-backup-* file)",
                    file=sys.stderr,
                )
            script_action = ("delete",)
        else:
            print("ccc statusline: nothing installed by ccc (no change)")
            return 0
    elif state in ("none", "direct"):
        result["statusLine"] = _fresh_statusline(ccc)
    elif state == "chain":  # already ours — regenerate the script, keep the pointer
        original = _read_recorded_original(chain_path) or {}
        script_action = ("write", _render_chain_script(ccc, original))
        result["statusLine"] = {"type": "command", "command": f"bash {chain_path}"}
    else:  # foreign statusLine present
        if not chain:
            _print_foreign_refusal(settings.get("statusLine", {}), chain_path)
            return 1
        original = (
            settings.get("statusLine") if isinstance(settings.get("statusLine"), dict) else {}
        )
        script_action = ("write", _render_chain_script(ccc, original or {}))
        result["statusLine"] = {"type": "command", "command": f"bash {chain_path}"}

    return _apply_statusline(path, settings, result, chain_path, script_action, dry_run=dry_run)


def _apply_statusline(
    path: Path,
    old: dict,
    new: dict,
    chain_path: Path,
    script_action: tuple[str, str] | tuple[str] | None,
    *,
    dry_run: bool,
) -> int:
    old_text = _render(old)
    new_text = _render(new)
    settings_changed = old_text != new_text
    if not settings_changed and script_action is None:
        print("ccc statusline: already up to date (no change)")
        return 0
    if settings_changed:
        _print_diff(path, old_text, new_text)
    if script_action is not None:
        verb = "write" if script_action[0] == "write" else "delete"
        print(f"\n[statusline chain script] {verb}: {chain_path}")
    if dry_run:
        print("\n[dry-run] no changes written (statusline)")
        return 0
    refusal = settings_write_refusal(path)
    if refusal:
        _print_write_refusal("statusline", refusal)
        return 1
    backup = backup_settings(path) if settings_changed else None
    # Write the script BEFORE repointing settings (settings never point at a missing
    # script); for delete, drop the settings pointer first, then remove the script.
    if script_action is not None and script_action[0] == "write":
        _write_script(chain_path, script_action[1])  # type: ignore[misc]
    if settings_changed:
        _write_through(path, new_text)
    if script_action is not None and script_action[0] == "delete":
        try:
            chain_path.unlink()
        except OSError:
            pass
    if backup:
        print(f"backed up previous settings → {backup}")
    print(f"statusline updated → {path}")
    return 0
