#!/usr/bin/env python3
"""One terminal surface's title: the generation key, the title composer, the OSC 2 write.

ccc titles a session's tab with the xterm window-title escape ``ESC ] 2 ; <title> BEL``
written to the session's tty (tp#3467 B8): every terminal honours it (Ghostty shows it as
the tab title, Terminal.app and iTerm2 too), no Apple event is needed, and nothing reads
the title back. What ccc last wrote is kept here instead, in one small state file per
surface, so an unchanged title is never rewritten and a later writer knows what is shown.

**Surface-generation key** (:func:`surface_key`). TTYs are reused: a closed tab's
``/dev/ttys004`` comes back for the next tab. Every per-tab cache (the badge, the tab
colour, this title state) is keyed by the tty slug PLUS the generation of the surface on
it: the launcher's ``TERM_OPEN_ID`` when the tab was opened by ``term-open``, else the
tty's session-leader pid and its start time. A reused tty therefore starts with no badge,
no colour and no title state, never a stale one.

**Title composer** (:func:`apply`). The title is ``<marker | badge> <rest>``, the core
being ``"<badge> <AIM words>"`` (``tabsymbol``): a tab shows ONE leading symbol, so an
active marker takes the core's palette badge slot (tp#3593, :func:`strip_badge`) and the
badge comes back when the marker clears. The parts come from different writers: ccc sets
the core (``ccc set-aim``, the SessionStart hook, the daemon's sync), hooks and the shell
set the marker (``ccc tab-symbol -W on|off`` for the wait marker, ``-D on|off`` for the
done marker). Each writer changes ITS part of the state under one lock and the composer
writes the whole title, so a wait marker set while ``ccc set-aim`` runs keeps both. The
wait and the done marker exclude each other: setting one clears the other, the wait
marker winning when one change sets both. A *bare* core (a staff tab's ``tab_name``) is
written whole, without a marker.

**Claim revision**. A core is computed from the tab's badge claim; a writer that changed the
claim (a successor taking over its predecessor's badge) bumps the surface's ``rev``, and a
core planned against an older revision is rejected, so a title computed before the claim
changed never overwrites the newer one.

**Status colour** (:func:`set_status_color`): only through the external launcher's
``color`` verb when ``launcher = "term-open"`` (best effort: exit 3 = no colour path on
that terminal, ignored); no other launcher gets a status colour from here. OSC 6 (iTerm2's
tab colour escape) is written by the iTerm adapter paths only (:mod:`command_center.tabcolor`).

A terminal's own hand-set tab name (Ghostty's "name override") wins over OSC 2; ccc does
not fight it. Stdlib only and import-light: the shell hook path runs this per ``cd``.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from .rolemark import PALETTE, badge_cache_dir

#: Env override of the title state directory (tests, ``ccc demo``).
TITLE_DIR_ENV = "CCC_TAB_TITLE_DIR"
#: The iTerm2 backend name (``terminal.BACKEND_ITERM``; not imported: keep this module light).
_ITERM = "iterm"

_TTY_DEVICE_RE = re.compile(r"^/dev/(tty[A-Za-z]*[0-9]+)$")
#: Every C0 control (ESC and BEL included), DEL and every C1 control: a title carrying one
#: could end the escape early or start another one.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
#: What a ``TERM_OPEN_ID`` may hold in a key (the launcher's request-id alphabet minus
#: ``_`` and ``.``, which the iTerm badge-file names and the ``.dir`` sidecars use).
_ID_UNSAFE_RE = re.compile(r"[^A-Za-z0-9-]")


def title_dir() -> Path:
    """The directory of the per-surface title state files (env-overridable)."""
    env = os.environ.get(TITLE_DIR_ENV)
    return Path(env) if env else Path.home() / ".cache" / "ccc-tab-title"


def tty_slug(tty: str) -> str:
    """``/dev/ttys004`` → ``ttys004``; ``""`` for anything that is not a tty device."""
    match = _TTY_DEVICE_RE.match(tty or "")
    return match.group(1) if match else ""


def surface_key(tty: str, term_id: str = "", leader: int = 0, leader_start: str = "") -> str:
    """The surface-generation cache key of *tty*, or ``""`` when it cannot be proven.

    ``tty-<slug>-t<TERM_OPEN_ID>`` for a tab the launcher opened, else
    ``tty-<slug>-s<leader pid>-<hash of its start time>``. Pure.
    """
    slug = tty_slug(tty)
    if not slug:
        return ""
    clean_id = _ID_UNSAFE_RE.sub("-", term_id or "").strip("-")
    if clean_id:
        return f"tty-{slug}-t{clean_id}"
    if leader > 0 and leader_start:
        stamp = hashlib.md5(leader_start.encode("utf-8")).hexdigest()[:8]  # noqa: S324
        return f"tty-{slug}-s{leader}-{stamp}"
    return ""


def _pid_start(pid: int) -> str:
    """``ps``'s start stamp of *pid* (``""`` when gone or unreadable). Its own ``ps`` run,
    not ``terminal.pid_start``: the shell hook path must not import the terminal layer."""
    if pid <= 0:
        return ""
    try:
        out = subprocess.run(  # noqa: S603  (fixed argv, no shell)
            ["/bin/ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


#: A surface key as :func:`surface_key` builds it: tty slug, then the launcher id or the
#: session leader's pid and start-stamp hash.
_SURFACE_KEY_RE = re.compile(
    r"^tty-(tty[A-Za-z]*[0-9]+)-(?:t[A-Za-z0-9-]+|s([0-9]+)-([0-9a-f]{8}))$"
)
_PS_ROW_RE = re.compile(r"^\s*([0-9]+)\s+(\S+)\s+(.*?)\s*$")


def read_procs(timeout: float = 5.0) -> dict[int, tuple[str, str]] | None:
    """``{pid: (tty, lstart)}`` of every process from ONE ``ps -A`` read (tp#3515).

    The tty is ``ps``'s ``tty`` column (``ttys004``, ``??`` for none), the start stamp the
    same ``lstart`` text :func:`_pid_start` hashes into a key. ``None`` when ``ps`` fails,
    times out or lists nothing: the caller then proves no surface gone (fail closed).
    """
    try:
        out = subprocess.run(  # noqa: S603  (fixed argv, no shell)
            ["/bin/ps", "-A", "-o", "pid=,tty=,lstart="],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    procs: dict[int, tuple[str, str]] = {}
    for line in out.stdout.splitlines():
        match = _PS_ROW_RE.match(line)
        if match:
            procs[int(match.group(1))] = (match.group(2), match.group(3))
    return procs or None


def surface_gone(key: str, procs: dict[int, tuple[str, str]] | None) -> bool:
    """True when the process table *procs* (:func:`read_procs`) proves surface *key*'s tab
    closed (tp#3515); anything unprovable is False (fail closed).

    A leader key (``-s<pid>-<stamp>``) is gone when its session leader is absent or the pid
    now runs with another start stamp (recycled): a closed tab's login shell exits, an open
    tab's never does, whatever runs in it. A launcher key (``-t<id>``) has no pid, so it is
    gone only when NO process holds its tty any more; a reused tty keeps it (unprovable).
    Any other key shape (an iTerm session id) is never judged here.
    """
    match = _SURFACE_KEY_RE.match(key or "")
    if not match or not procs:
        return False
    tty, leader, stamp = match.groups()
    if leader:
        row = procs.get(int(leader))
        if row is None:
            return True
        return hashlib.md5(row[1].encode("utf-8")).hexdigest()[:8] != stamp  # noqa: S324
    return all(proc_tty != tty for proc_tty, _start in procs.values())


def key_for_pid(pid: int, tty: str, term_id: str = "") -> str:
    """The surface key of the tab *pid* runs in on *tty*: its session leader is
    ``getsid(pid)`` (the shell's login session the tab started). ``""`` when unknown."""
    if not tty_slug(tty):
        return ""
    if term_id:
        return surface_key(tty, term_id)
    try:
        leader = os.getsid(pid) if pid > 0 else 0
    except OSError:
        return ""
    return surface_key(tty, leader=leader, leader_start=_pid_start(leader) if leader else "")


def tty_leader(tty: str) -> int:
    """The session-leader pid on *tty* (``ps -t``, stat flag ``s``), 0 when none is found."""
    slug = tty_slug(tty)
    if not slug:
        return 0
    try:
        out = subprocess.run(  # noqa: S603  (fixed argv, no shell)
            ["/bin/ps", "-t", slug, "-o", "pid=,stat="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    leaders = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and "s" in parts[1]:
            leaders.append(int(parts[0]))
    return min(leaders) if leaders else 0


def own_tty() -> str:
    """This process's terminal device (stdin, stderr, then stdout), ``""`` without one."""
    for fd in (0, 2, 1):
        with contextlib.suppress(OSError):
            name = os.ttyname(fd)
            if tty_slug(name):
                return name
    return ""


def own_term_id() -> str:
    """``$TERM_OPEN_ID`` when it is a request id the launcher could have set, else ``""``."""
    from .termopen import valid_request_id  # pylint: disable=import-outside-toplevel

    value = os.environ.get("TERM_OPEN_ID", "").strip()
    return value if valid_request_id(value) else ""


def _ancestor_ttys() -> set[str]:
    """The tty slugs of this process and its ancestors, from ONE ``ps -A`` read.

    A hook has no terminal of its own, but its ``claude`` ancestor runs on the tab, and
    the hook inherited that tab's environment (``$TERM_OPEN_ID``) through it. Empty when
    ``ps`` fails.
    """
    try:
        out = subprocess.run(  # noqa: S603  (fixed argv, no shell)
            ["/bin/ps", "-A", "-o", "pid=,ppid=,tty="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    rows: dict[int, tuple[int, str]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            rows[int(parts[0])] = (int(parts[1]), parts[2])
    ttys: set[str] = set()
    pid = os.getpid()
    seen: set[int] = set()
    while pid > 1 and pid in rows and pid not in seen:
        seen.add(pid)
        pid, tty = rows[pid]
        if tty_slug(f"/dev/{tty}"):
            ttys.add(tty)
    return ttys


def _caller_on(tty: str) -> bool:
    """True when this process runs in the tab on *tty*: its terminal, or an ancestor's."""
    return tty == own_tty() or tty_slug(tty) in _ancestor_ttys()


def _newest(path: Path, *extra: Path) -> float:
    stamps = []
    for item in (path, *extra):
        with contextlib.suppress(OSError):
            stamps.append(item.stat().st_mtime)
    return max(stamps, default=0.0)


def stored_key(tty: str) -> str:
    """The key some writer IN the tab on *tty* already stored, ``""`` when none is known.

    A process naming another tab (``ccc tab-symbol -T``) cannot see that tab's
    ``$TERM_OPEN_ID``, so the key is found where the tab put it: its badge claim (the shell
    hook, running in the tab), else its title state. A claim the process table proves
    closed (:func:`surface_gone`) is skipped; among the rest a badge claim beats a title
    state, then the most recently touched wins (an older claim is a reused tty's
    predecessor).
    """
    slug = tty_slug(tty)
    if not slug:
        return ""
    prefix = f"tty-{slug}-"
    procs = read_procs()
    best: tuple[int, float, str] = (-1, 0.0, "")
    badges = badge_cache_dir()
    for directory, suffix, rank in ((badges, "", 1), (title_dir(), ".json", 0)):
        try:
            names = [p.name for p in directory.iterdir()]
        except OSError:
            continue
        for name in names:
            if not name.startswith(prefix) or not name.endswith(suffix):
                continue
            key = name[: len(name) - len(suffix)]
            if not _SURFACE_KEY_RE.match(key) or surface_gone(key, procs):
                continue
            extra = (directory / f"{key}.dir",) if rank else ()
            candidate = (rank, _newest(directory / name, *extra), key)
            best = max(best, candidate)
    return best[2]


def key_for_tty(tty: str) -> str:
    """The surface key of the tab on *tty*, ``""`` when it cannot be proven.

    A process running in that tab (the shell hook; a hook whose ``claude`` ancestor runs
    there) builds it: its ``$TERM_OPEN_ID``, else the tty's session leader. A process
    naming ANOTHER tab (``-T``) must not use its own ``$TERM_OPEN_ID``: it looks up the
    key that tab stored (:func:`stored_key`, tp#3593).
    """
    if not tty_slug(tty):
        return ""
    if not _caller_on(tty):
        return stored_key(tty)
    term_id = own_term_id()
    if term_id:
        return surface_key(tty, term_id)
    if tty == own_tty():
        return key_for_pid(os.getpid(), tty)
    leader = tty_leader(tty)
    return surface_key(tty, leader=leader, leader_start=_pid_start(leader) if leader else "")


def clean_title(text: str) -> str:
    """*text* without ESC, BEL or any other C0/C1 control character."""
    return _CONTROL_RE.sub("", text or "")


#: The palette glyphs, longest first: a leading badge is matched by its exact prefix.
_BADGES_LONGEST_FIRST: tuple[str, ...] = tuple(sorted(PALETTE, key=len, reverse=True))


def strip_badge(core: str) -> str:
    """*core* without its leading palette badge and the single space after it (tp#3593).

    A badge-less core (``" <name>"``, a leading space) loses that space; a core whose
    first glyph is not a palette badge is returned whole.
    """
    for badge in _BADGES_LONGEST_FIRST:
        if core.startswith(badge):
            rest = core[len(badge) :]
            return rest[1:] if rest.startswith(" ") else rest
    return core[1:] if core.startswith(" ") else core


def compose(wait: str, core: str, *, bare: bool = False, done: str = "") -> str:
    """The whole title: *core*, or ``<wait or done marker><core minus its badge>``.

    An active marker takes the badge's slot (:func:`strip_badge`), so the tab keeps ONE
    leading symbol; the marker is used as given (the defaults carry their trailing
    space). A *bare* core (a staff tab) is never marked.
    """
    if not core:
        return ""
    marker = wait or done
    return clean_title(core if bare or not marker else f"{marker}{strip_badge(core)}")


@dataclass
class TitleState:  # pylint: disable=too-many-instance-attributes  # one flat state record
    """What one surface's title is made of, and what ccc last wrote to it."""

    tty: str = ""
    core: str = ""
    wait: str = ""
    done: str = ""
    bare: bool = False
    written: str = ""
    color: str = ""
    rev: int = 0


def _state_path(key: str) -> Path:
    return title_dir() / f"{key}.json"


def load(key: str) -> TitleState:
    """The state of surface *key* (an empty one when absent or unreadable)."""
    try:
        raw = json.loads(_state_path(key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return TitleState()
    if not isinstance(raw, dict):
        return TitleState()
    blank = asdict(TitleState())
    return TitleState(
        **{k: v for k, v in raw.items() if k in blank and isinstance(v, type(blank[k]))}
    )


def _save(key: str, state: TitleState) -> None:
    path = _state_path(key)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with contextlib.suppress(OSError):
        tmp.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)


def last_written(key: str) -> str:
    """The title ccc last wrote to surface *key* (``""`` when none)."""
    return load(key).written if key else ""


def _locked() -> contextlib.AbstractContextManager[bool]:
    """Hold the title directory's ``.lock`` (every surface's state changes under it)."""
    return dir_lock(title_dir())


@contextlib.contextmanager
def dir_lock(directory: Path) -> Iterator[bool]:
    """Hold *directory*'s ``.lock`` (``flock``, exclusive); yields whether it is held."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / ".lock").open("w", encoding="utf-8")
    except OSError:
        yield False
        return
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def write_tty_raw(tty: str, payload: str) -> bool:
    """Write *payload* to the tty device *tty*; True on success (never raises).

    A Claude Code hook has no controlling terminal, so ``/dev/tty`` fails there; the pane's
    device is still writable by the same user.
    """
    if not tty_slug(tty):
        return False
    try:
        with open(tty, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except OSError:
        return False
    return True


#: The tty writer :func:`write_title` uses (the test suite swaps in a recorder).
_write_tty: Callable[[str, str], bool] = write_tty_raw


def osc_title(title: str, backend: str = "") -> str:
    """The escape(s) that set *title*: OSC 2, plus OSC 1 (the tab label) under iTerm2."""
    clean = clean_title(title)
    seq = f"\033]2;{clean}\007"
    if backend == _ITERM:
        seq += f"\033]1;{clean}\007"
    return seq


def write_title(tty: str, title: str, backend: str = "", *, refresh: bool = False) -> bool:
    """Write *title* (controls stripped) to *tty* as OSC 2; True on success.

    *refresh* sends a one-space-longer title first, in the same write: Ghostty keeps the last
    OSC 2 title in its terminal state and ignores a repeat of it, so re-sending the shown
    title alone cannot repaint a tab whose title was dropped (a fixed ``title`` config).
    """
    payload = osc_title(f"{title} ", backend) if refresh else ""
    return _write_tty(tty, payload + osc_title(title, backend))


@dataclass(frozen=True)
class Change:
    """One :func:`apply` request: the parts to change (``None`` = keep)."""

    core: str | None = None
    wait: str | None = None
    done: str | None = None
    bare: bool | None = None
    # The claim revision the core was planned against (None = not claim-bound); *bump*
    # marks the write that follows a claim change: the surface's revision moves past it.
    rev: int | None = None
    bump: bool = False


def _apply_markers(state: TitleState, change: Change) -> None:
    """Apply *change*'s markers: done first, then wait; a set marker clears the other one,
    so the wait marker wins a change that sets both."""
    if change.done is not None:
        state.done = clean_title(change.done)
        if state.done:
            state.wait = ""
    if change.wait is not None:
        state.wait = clean_title(change.wait)
        if state.wait:
            state.done = ""


def apply(  # pylint: disable=too-many-arguments
    key: str,
    tty: str,
    change: Change,
    *,
    backend: str = "",
    force: bool = False,
    guard: Callable[[], bool] | None = None,
) -> str | None:
    """Update surface *key*'s state with *change*, then compose and write its title.

    Under the title lock: load the state, apply *change*, compose. An unchanged title is
    not rewritten unless *force*; *guard* (the registry identity check) runs only when a
    write is due and vetoes it. Returns the title the surface now shows as far as ccc
    knows (its last written title), or ``None`` when nothing could be written or the
    state has no core yet (a wait marker alone is recorded, never written). A *change*
    planned against an older claim revision than the surface's is rejected whole (None,
    nothing changed); one with ``bump`` moves the revision past its own.
    """
    if not key:
        return None
    with _locked() as locked:
        if not locked:
            return None
        state = load(key)
        if change.rev is not None and change.rev < state.rev:
            return None  # a stale plan: the claim changed after it was computed
        if change.bump:
            state.rev = max(state.rev, change.rev or 0) + 1
        if tty and tty_slug(tty):
            state.tty = tty
        if change.core is not None:
            state.core = clean_title(change.core)
        _apply_markers(state, change)
        if change.bare is not None:
            state.bare = change.bare
        title = compose(state.wait, state.core, bare=state.bare, done=state.done)
        if title and state.tty and (force or title != state.written):
            refresh = title == state.written  # forced repeat: make the terminal repaint
            if (guard is None or guard()) and write_title(
                state.tty, title, backend, refresh=refresh
            ):
                state.written = title
        _save(key, state)
        return state.written if title and state.written == title else None


def set_status_color(key: str, tty: str, name: str, *, backend: str = "") -> bool:
    """Colour the tab through ``<term_open_cmd> color`` (``launcher = "term-open"`` only).

    Best effort: any other launcher, a refusal (exit 3: no colour path on that terminal)
    or an unchanged colour does nothing. True when the launcher coloured the tab.
    """
    if not key or not name or not tty_slug(tty):
        return False
    from . import config, termopen  # pylint: disable=import-outside-toplevel

    if str(getattr(config.load_config(), "launcher", "") or "") != termopen.LAUNCHER:
        return False
    with _locked() as locked:
        if not locked:
            return False
        state = load(key)
        if state.color == name:
            return False
        result = termopen.drive("color", tty, backend, [name])
        if result.outcome != termopen.DELIVERED:
            return False
        state.color = name
        if not state.tty:
            state.tty = tty
        _save(key, state)
    return True


def forget(key: str) -> bool:
    """Drop surface *key*'s title state (its surface is gone); True when a file went."""
    if not key:
        return False
    with _locked():
        try:
            _state_path(key).unlink()
        except OSError:
            return False
    return True
