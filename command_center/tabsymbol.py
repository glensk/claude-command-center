#!/usr/bin/env python3
"""Per-iTerm-tab unique colored symbol, shared by the shell and the TUI.

Goal: when several Claude Code sessions run in the *same folder*, their command
center rows look identical. To tell them apart, every iTerm tab is given a
distinct colored emoji ("badge"). The badge is shown in two places that must
agree without coordinating:

* the iTerm tab **title** — prepended by the zsh ``chpwd`` hook
  (``_repo_tab_color_hook``) which calls ``ccc tab-symbol`` once per tab, and
* the **command center row** — read by the TUI for each session via its stored
  ``iterm_session_id``.

The badge is keyed to the iTerm tab (``$ITERM_SESSION_ID``), not the Claude
session, so it is assigned at folder-entry time (before ``claude`` even runs) and
survives every ``cd`` within the tab. Assignment is filesystem-backed (one small
file per tab, mirroring the sibling ``~/.cache/iterm-tab-rgb/`` cache used by the
tab-color system) so no daemon or DB coordination is needed: the shell writes,
the TUI reads.

The ``chpwd`` hook only fires on ``cd``, never while a CLI holds the foreground,
so a badge assigned *mid-session* would show in the TUI row but never reach the
tab title. :func:`seed_title` (called from the ``SessionStart`` hook) and
:func:`sync_live` (called from the daemon every pass and by ``ccc tab-symbol
--sync``) close that gap: they assign a badge if missing and push ``"<badge>
<leaf>"`` to the running tab's title via AppleScript, **preserving** any leading
``set-iterm-wait-marker.sh`` "🔴 " marker so a waiting tab is not reset.

Colored emoji are used (not ANSI-styled glyphs) so the *exact same character*
renders identically in the terminal table and the iTerm tab title — no separate
color channel to keep in sync.

A session that adopted an llm-staff role (``staff adopt -a <agent>``, tp#1288) shows its
agent's ``symbol:`` (agent.yaml, :mod:`command_center.staffrole`) INSTEAD of the tab's
badge — in the tab title and in its row alike (:func:`badge_for`, :func:`cell_for`). The tab
keeps its palette badge claimed underneath, so the title falls back to it when the binding
goes. :func:`known_badges` (palette + agent symbols) is what :func:`healed_title` strips, so
an agent symbol is never stacked on a badge.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=too-many-lines  # badges, titles, title sync and the heal watcher of one tab
import contextlib
import dataclasses
import fcntl
import hashlib
import os
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

# The badge palette and the role-mark file live in the stdlib-only `rolemark` (the lean
# `ccc statusline` path, tp#1806); re-exported so `tabsymbol.PALETTE` & co. keep working.
from .rolemark import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    BADGES,
    PALETTE,
    role_mark_dir,
    sync_role_mark,
)

if TYPE_CHECKING:
    from .config import Config
    from .models import Session
    from .store import Store

# The "waiting for input" marker that ``set-iterm-wait-marker.sh`` prepends to a
# tab title (overridable there via ``$CLAUDE_WAIT_MARKER``). The title-sync below
# preserves it, so seeding a badge never strips a session's "waiting" indicator.
_DEFAULT_WAIT_MARKER = "🔴 "

# Visible width of a badge cell ("<emoji> "): emoji renders as 2 cells + 1 space.
# The no-badge fallback pads to the same width so folder names stay column-aligned.
_CELL_PAD = "   "


def cache_dir() -> Path:
    """Directory holding one ``<slug>`` file per tab (env-overridable for tests)."""
    env = os.environ.get("CCC_TAB_SYMBOL_DIR")
    return Path(env) if env else Path.home() / ".cache" / "iterm-tab-symbol"


def slug(iterm_session_id: str) -> str:
    """Filesystem-safe key for a tab, matching the zsh ``${ITERM_SESSION_ID//:/_}``."""
    return iterm_session_id.replace(":", "_")


def read(iterm_session_id: str | None) -> str | None:
    """Return the badge already assigned to *iterm_session_id*, or ``None``."""
    if not iterm_session_id:
        return None
    path = cache_dir() / slug(iterm_session_id)
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def cell(iterm_session_id: str | None, *, show: bool = True) -> str:
    """Render a fixed-width ``"<emoji> "`` badge cell (blank-padded otherwise).

    Pass ``show=False`` for a session whose process is gone (parked / finished): its
    badge no longer maps to any live iTerm tab — the tab was closed, and its
    ``$ITERM_SESSION_ID`` may since have been recycled by an unrelated shell — so
    showing the emoji would point at a tab that isn't there. The cell still pads to
    the same width so the folder column stays aligned.
    """
    badge = read(iterm_session_id) if show else None
    return f"{badge} " if badge else _CELL_PAD


def _repo_key(cwd_or_repo: str, root: str | None = None) -> str:
    """Normalize a cwd (or bare repo id) to a stable key so cwd and repo-name agree.

    A path-like input (absolute, ``~``-relative, or containing a slash) is reduced to
    its :func:`command_center.colors.short_folder` — the ``category/repo`` label the tab
    title and TUI row already show — so the shell hook (``ccc tab-symbol --print <cwd>``)
    and the TUI/ls row, both fed the same cwd under the same config, resolve to the same
    key. A bare token (e.g. a repo name) is used verbatim.

    *root* is the already-resolved :func:`command_center.repos.repo_root`. Pass it when
    rendering a whole listing: omitting it makes ``short_folder`` resolve the tree root
    per call, i.e. one config read per ROW (629 of them on a big table). ``None`` keeps
    the on-demand resolution, so a one-shot caller needs no change.
    """
    text = (cwd_or_repo or "").strip()
    if not text:
        return ""
    if text.startswith(("/", "~")) or "/" in text:
        from . import colors  # lazy: keep the shell-hook (``ccc tab-symbol``) import light

        return colors.short_folder(os.path.expanduser(text), root)
    return text


def symbol_for_repo(cwd_or_repo: str, root: str | None = None) -> str:
    """A deterministic badge for a repo/cwd — a stable hash into :data:`PALETTE`.

    The same input maps to the same emoji forever, with **no** shared cache, so a
    plain-terminal shell hook and the TUI/ls row agree without coordinating. The live
    iTerm-tab cache (:func:`assign` / :func:`read`) overrides this wherever present, so
    the author's real per-tab assignments still win on his machine; this is the generic
    fallback that makes every session — and every plain terminal — show a symbol.

    *root* is the pre-resolved repo-tree root (see :func:`_repo_key`); the badge itself
    is identical either way, it only saves the per-call root resolution.

    Returns ``""`` for an empty key (no cwd to key on).
    """
    key = _repo_key(cwd_or_repo, root)
    if not key:
        return ""
    digest = hashlib.md5(key.encode("utf-8")).hexdigest()  # noqa: S324 (non-crypto: stable slot)
    return PALETTE[int(digest, 16) % len(PALETTE)]


def cell_for(
    iterm_session_id: str | None,
    cwd: str,
    *,
    live: bool = True,
    root: str | None = None,
    session_id: str | None = None,
) -> str:
    """Fixed-width ``"<emoji> "`` badge cell for a row: live tab cache, else deterministic.

    Resolution mirrors the tab title: a *live* session's claimed iTerm-tab badge wins (so
    same-folder sessions stay distinguishable exactly as their tabs are), and every other
    row falls back to :func:`symbol_for_repo` for *cwd* — a stable per-repo symbol that
    needs no live tab. So a parked/finished row, a demo row, or a plain-terminal session
    all still show their repo's symbol (the cell only blanks when there is no cwd at all).

    This is the per-ROW entry point, so *root* matters here: the TUI and ``ccc ls``
    resolve :func:`command_center.repos.repo_root` once per listing and pass it down
    rather than paying a config read (and, before the memo, a TOML parse) per row.

    With *session_id*, a session that adopted a staff role shows its agent's symbol
    first (tp#1288) — live or not: the role is a property of the session, not the tab.
    """
    badge = (
        role_symbol(session_id)
        or (read(iterm_session_id) if live else None)
        or symbol_for_repo(cwd, root)
    )
    return f"{badge} " if badge else _CELL_PAD


_SHAPE = {emoji: shape for emoji, shape, _color in BADGES}
_COLOR = {emoji: color for emoji, _shape, color in BADGES}


def _folder_path(directory: Path, own: str) -> Path:
    """Sidecar recording a tab's folder, so badges stay distinct *within* a folder."""
    return directory / f"{own}.dir"


def _scan(directory: Path, own: str) -> tuple[set[str], dict[str, str], list[Path]]:
    """Inspect other tabs: globally-used badges, each badge's folder, files oldest-first."""
    used: set[str] = set()
    folder_of: dict[str, str] = {}
    files: list[Path] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return used, folder_of, files
    for entry in entries:
        if entry.name == own or entry.name == ".lock" or entry.suffix == ".dir":
            continue
        if not entry.is_file():
            continue
        try:
            value = entry.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not value:
            continue
        used.add(value)
        files.append(entry)
        try:
            folder_of[value] = (
                _folder_path(directory, entry.name).read_text(encoding="utf-8").strip()
            )
        except OSError:
            folder_of[value] = ""
    files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0)
    return used, folder_of, files


def _shape_color_counts(badges: Iterable[str]) -> tuple[dict[str, int], dict[str, int]]:
    """Tally how many of *badges* wear each shape and each color family."""
    shape_count: dict[str, int] = {}
    color_count: dict[str, int] = {}
    for badge in badges:
        shape = _SHAPE.get(badge, "")
        color = _COLOR.get(badge, "")
        shape_count[shape] = shape_count.get(shape, 0) + 1
        color_count[color] = color_count.get(color, 0) + 1
    return shape_count, color_count


def _pick(used: set[str], folder_of: dict[str, str], folder: str) -> str | None:
    """Most-distinct free badge, derived from *all* currently-open badges.

    Lexicographic preference (lowest count wins), so a new tab gets — if possible —
    a shape and a color that no open tab is already wearing:

    1. shape unused *in this folder*  — the same-folder guarantee badges exist for
    2. color unused in this folder
    3. shape unused *globally* (across every open tab, any folder)
    4. color unused globally
    5. palette order (front-loaded for distinctness) as the final tiebreak

    Folder-distinctness stays primary so two sessions sharing one folder are never
    pushed together to free up a globally-rare glyph; among badges equally good for
    the folder, the globally-rarest shape/color wins — so distinct folders also drift
    apart instead of both marching down the palette head.
    """
    free = [(e, s, c) for e, s, c in BADGES if e not in used]
    if not free:
        return None
    siblings = [badge for badge, fld in folder_of.items() if fld == folder]
    folder_shape, folder_color = _shape_color_counts(siblings)
    global_shape, global_color = _shape_color_counts(folder_of)  # every other open tab
    return min(
        free,
        key=lambda b: (
            folder_shape.get(b[1], 0),
            folder_color.get(b[2], 0),
            global_shape.get(b[1], 0),
            global_color.get(b[2], 0),
            PALETTE.index(b[0]),
        ),
    )[0]


def assign(iterm_session_id: str | None, folder: str = "") -> str | None:
    """Return *iterm_session_id*'s badge, claiming the most-distinct free one if needed.

    Idempotent: a tab keeps its badge across ``cd``s. The chosen badge maximizes
    shape- then color-distinctness *among other tabs in the same folder* first (the
    whole point — same-folder sessions look as different as possible), then among
    **all** open tabs globally, so a new tab also prefers a shape and color no other
    tab is wearing; ties fall back to palette order. Claiming is serialized with a
    directory lock so two tabs
    opening at once never grab the same emoji. When the palette is globally
    exhausted the oldest other tab's badge is reclaimed (its file removed, so that
    tab re-claims on its next ``cd``). *folder* groups tabs (typically the cwd).
    """
    if not iterm_session_id:
        return None
    directory = cache_dir()
    own = slug(iterm_session_id)
    own_path = directory / own
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    lock_path = directory / ".lock"
    with contextlib.ExitStack() as stack:
        try:
            lock = lock_path.open("w", encoding="utf-8")
        except OSError:
            return read(iterm_session_id)
        stack.callback(lock.close)
        with contextlib.suppress(OSError):
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            stack.callback(lambda: fcntl.flock(lock.fileno(), fcntl.LOCK_UN))
        used, folder_of, files = _scan(directory, own)
        existing = read(iterm_session_id)
        if existing in PALETTE:
            # Keep the badge, but refresh the folder sidecar (the tab may have cd'd).
            with contextlib.suppress(OSError):
                _folder_path(directory, own).write_text(folder, encoding="utf-8")
            return existing
        chosen = _pick(used, folder_of, folder)
        if chosen is None and files:
            # Palette exhausted: steal the least-recently-touched tab's badge.
            reclaimed = files[0]
            chosen = reclaimed.read_text(encoding="utf-8").strip()
            with contextlib.suppress(OSError):
                reclaimed.unlink()
                _folder_path(directory, reclaimed.name).unlink()
        if chosen is None:
            chosen = PALETTE[0]
        with contextlib.suppress(OSError):
            own_path.write_text(chosen, encoding="utf-8")
            _folder_path(directory, own).write_text(folder, encoding="utf-8")
        return chosen


def role_symbol(session_id: str | None) -> str | None:
    """The agent symbol of *session_id*'s adopted staff role, unless it is a palette badge."""
    from . import staffrole  # lazy

    symbol = staffrole.session_symbol(session_id)
    return symbol if symbol and symbol not in PALETTE else None


def badge_for(session: Session, iterm_session_id: str | None = None) -> str | None:
    """The symbol *session*'s tab title leads with: its agent's symbol, else the tab badge.

    The tab's palette badge is claimed either way (:func:`assign`), so an adopted tab keeps
    its slot and falls back to it once the role binding is gone (tp#1288).
    """
    iid = iterm_session_id or session.iterm_session_id
    badge = assign(iid, folder=session.cwd)
    if not badge:
        return None
    return role_symbol(session.session_id) or badge


def known_badges() -> tuple[str, ...]:
    """Every symbol ccc may put at the front of a tab title: the palette, then agent symbols."""
    from . import staffrole  # lazy

    return PALETTE + tuple(sorted(staffrole.agent_symbols() - set(PALETTE)))


def _wait_marker(marker: str | None) -> str:
    """Resolve the wait marker to preserve (caller arg → env → default)."""
    if marker is not None:
        return marker
    return os.environ.get("CLAUDE_WAIT_MARKER", _DEFAULT_WAIT_MARKER)


_TAB_AIM_W = 40  # chars of the AIM appended to a tab title


def title_core(badge: str, cwd: str, aim: str | None = None, *, name: str | None = None) -> str:
    """The non-marker part of a tab title — ``"<badge> <leaf>"``, matching the zsh hook.

    Precedence is left to right, so a narrow tab truncates the least important part
    first: the badge, then *name* (the AIM words; the folder leaf without one), then —
    with *aim* (``aim_in_tab_title``) — the AIM: ``"<badge> <name> 🎯 <aim>"``.
    """
    from . import colors  # lazy: keep the shell-hook (``ccc tab-symbol``) import light

    head = name.strip() if name and name.strip() else colors.folder_split(cwd)[1]
    if not aim:
        return f"{badge} {head}"
    line = aim.splitlines()[0].strip()
    if len(line) > _TAB_AIM_W:
        line = line[: _TAB_AIM_W - 1] + "…"
    return f"{badge} {head} 🎯 {line}"


def staff_title(session: Session) -> str | None:
    """A staff session's whole tab title: its agent's ``"<symbol> <tab_name>"``, else None.

    The ``tab_name`` (tp#1366) always carries the agent's ``symbol`` (2026-10-28);
    an agent without one shows the bare name.
    """
    from . import staffrole  # lazy

    name = staffrole.session_tab_name(session.session_id)
    if not name:
        return None
    symbol = staffrole.session_symbol(session.session_id)
    return f"{symbol} {name}" if symbol else name


def aim_title_words(aim: str | None) -> str:
    """The AIM words a tab title shows (``fix decide: tp#1363`` → ``fix decide``, tp#1366).

    An AIM of ids only (``tp#2172``) shows its first line as is (tp#2211): the tab still
    shows the AIM, never the folder leaf it showed before.
    """
    from . import aimtext  # lazy

    words = aimtext.title_words(aim, _TAB_AIM_W)
    if words or not aim or not aim.strip():
        return words
    return aimtext.clip(aim.strip(), _TAB_AIM_W).strip()


_WINDOW_AIM_W = 80  # chars of the AIM a window title (OSC 2) shows


def _title_marker(title: str) -> str:
    """The leading marker glyph of *title* (``🟧 user@host | ~`` → ``🟧``), else ``""``.

    A marker is a first word of at most three characters that are all symbols (no letter,
    digit or ASCII punctuation), followed by a space — a shell's work/private category
    emoji, kept when the window title is replaced by the AIM.
    """
    head, sep, _rest = title.partition(" ")
    if not sep or not head or len(head) > 3:
        return ""
    if any(ord(ch) < 0x2000 or ch.isalnum() for ch in head):
        return ""
    return head


def window_title(current: str | None, aim: str | None) -> str | None:
    """The window title for *aim*: ``"<marker> <AIM first line>"`` (tp#2211), else None.

    The marker is the one *current* starts with (:func:`_title_marker`); the AIM keeps its
    work-item ids (the title bar has room) and is clipped to 80 chars.
    """
    from . import aimtext  # lazy

    if not aim or not aim.strip():
        return None
    line = aimtext.clip(aim.strip(), _WINDOW_AIM_W).strip()
    marker = _title_marker(current or "")
    return f"{marker} {line}" if marker else line


def push_window_title(session: Session) -> bool:
    """Set *session*'s window title (OSC 2 to its pane's tty) to its AIM; True if written.

    The tab label is the session name ccc sets via AppleScript; the title bar above the
    tabs shows the pane's OSC 2 window title, which a shell prompt set before ``claude``
    started (``user@host | dir``) and nothing refreshes while it runs. Best-effort: no
    iTerm, no tab or no AIM leaves it alone.
    """
    iid = session.iterm_session_id
    if not iid or not session.aim:
        return False
    from . import terminal  # lazy: AppleScript layer

    pane = terminal.read_session_pane(iid)
    if pane is None:
        return False
    tty, current = pane
    title = window_title(current, session.aim)
    if not title:
        return False
    if title == current:
        return True
    return terminal.write_window_title(tty, title)


def _session_core(session: Session, badge: str, cfg: Config) -> str:
    """*session*'s title core under *cfg* (tp#1366).

    A staff session's title is exactly its agent's ``tab_name`` (:func:`staff_title`).
    Otherwise, with ``aim_in_tab_title``, ``"<badge> <AIM words>"`` — the AIM without its
    work-item ids (:func:`aim_title_words`). Else ``"<badge> <folder leaf>"``.
    """
    staff = staff_title(session)
    if staff:
        return staff
    if cfg.aim_in_tab_title:
        words = aim_title_words(session.aim)
        if words:
            return title_core(badge, session.cwd, name=words)
    return title_core(badge, session.cwd)


def _write_titles(
    plain: dict[str, str],
    cas: dict[str, tuple[str, str]],
    marker: str,
    bare: dict[str, str] | None = None,
) -> dict[str, str]:
    """Run one batch of title writes: unconditional *plain* cores, compare-and-swap *cas*.

    *bare* holds staff tabs (tp#1366): their whole title is forced to the agent's
    ``tab_name``, which also drops the red wait *marker* the hooks put in front.
    Returns ``{UUID: name read back after the write}`` for every tab iTerm answered for
    (empty when it could not be run) — the only evidence :func:`_record_writes` accepts.
    """
    from . import tab_titles, terminal  # lazy: AppleScript layer, not needed on the read path

    seen: dict[str, str] = {}
    if bare:
        seen.update(terminal.set_session_titles(bare) or {})
    if plain:
        seen.update(terminal.set_session_titles_preserving(plain, marker=marker) or {})
    if cas:
        seen.update(tab_titles.set_titles_cas(cas, marker=marker) or {})
    return seen


def _shows(name: str | None, core: str, marker: str) -> bool:
    """True when the tab *name* read back is *core*, a leading wait *marker* aside."""
    if name is None:
        return False
    if name == core:
        return True
    return bool(marker) and name.startswith(marker) and name[len(marker) :] == core


def _record_writes(
    store: object,
    writes: list[tuple[str, str, str]],
    seen: dict[str, str] | None = None,
    marker: str = "",
) -> None:
    """Stamp ``title_written``/``title_generation`` for each ``(session_id, core, iid)``.

    Only a write the read-back *seen* (``{UUID: name}``) confirms is recorded (tp#1988):
    a compare-and-swap that did not fire, a timed-out or failed osascript leave the row's
    ``title_written`` as it was, so it never claims a title the tab does not show.
    Tolerates stand-in stores without a connection (unit tests of the title sync).
    """
    if not writes or getattr(store, "conn", None) is None:
        return
    from . import session_names, tab_titles  # lazy

    names = seen or {}
    for session_id, core, iid in writes:
        if not _shows(names.get(tab_titles.uuid_of(iid)), core, marker):
            continue
        session_names.record_title_write(store, session_id, core)  # type: ignore[arg-type]


def _plan_write(
    session: Session,
    core: str,
    plain: dict[str, str],
    cas: dict[str, tuple[str, str]],
    writes: list[tuple[str, str, str]],
    *,
    bare: dict[str, str] | None = None,
    force: bool = False,
) -> None:
    """File *session*'s *core* as an unconditional first write or a compare-and-swap.

    Once ccc has written a title (``title_written``) every later write is conditional on
    the tab still showing it — a title the user typed meanwhile is never replaced.
    *force* (an explicit AIM change by the user, tp#1988) writes unconditionally: the
    new AIM is the user's own intent, so it re-titles even a drifted tab.
    *bare*: when given, a staff session's core (exactly its ``tab_name``) goes there instead
    — written whole, wait marker included, so a staff tab never shows one (tp#1366).
    """
    iid = session.iterm_session_id or ""
    if bare is not None and core == staff_title(session):
        bare[iid] = core
    elif session.title_written and not force:
        cas[iid] = (session.title_written, core)
    else:
        plain[iid] = core
    if core != session.title_written:
        writes.append((session.session_id, core, iid))


def push_title(session: Session, *, marker: str | None = None) -> str | None:
    """Re-title ONE session's tab now (after its AIM changed). No-op without a tab/badge.

    The user just changed the AIM (``ccc set-aim`` / ``/aim``), so the write is
    unconditional (tp#1988): a tab whose title drifted from ``title_written`` is
    re-titled too. Never touches a frozen tab (``session_names.titles_frozen``).
    With ``aim_in_window_title`` the pane's window title follows the AIM too
    (:func:`push_window_title`, tp#2211).
    Returns the title core iTerm read back after the write, else None (done session, no
    tab, frozen tab, no badge, or the write was not confirmed) — so ``ccc set-aim`` can
    tell its caller whether the tab really shows the AIM (tp#2211).
    """
    iid = session.iterm_session_id
    if session.done or not iid:
        return None
    from . import config, session_names, tab_titles  # lazy

    if session_names.titles_frozen(session):
        return None
    cfg = config.load_config()
    if cfg.aim_in_window_title:
        try:
            push_window_title(session)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            pass  # the title bar is cosmetic: never fail an AIM change over it
    badge = badge_for(session)
    if not badge:
        return None
    core = _session_core(session, badge, cfg)
    plain: dict[str, str] = {}
    cas: dict[str, tuple[str, str]] = {}
    writes: list[tuple[str, str, str]] = []
    bare: dict[str, str] = {}
    _plan_write(session, core, plain, cas, writes, bare=bare, force=True)
    wait_marker = _wait_marker(marker)
    seen = _write_titles(plain, cas, wait_marker, bare)
    if writes:
        from .store import Store  # lazy: the hook / CLI callers hold no store here

        try:
            with Store() as store:
                _record_writes(store, writes, seen, wait_marker)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            pass  # bookkeeping only: the next sync re-records
    return core if _shows(seen.get(tab_titles.uuid_of(iid)), core, wait_marker) else None


def seed_title(
    iterm_session_id: str | None,
    cwd: str,
    *,
    marker: str | None = None,
    session: Session | None = None,
    store: Store | None = None,
) -> str | None:
    """Claim this tab's badge (if unassigned) and seed its iTerm title with it.

    Marker-preserving, so a tab already flagged "waiting" keeps its marker. Called at
    session start so a freshly-launched session's tab shows its badge immediately —
    without waiting for the next ``cd`` (the zsh hook) or the next daemon pass.
    With *session* the title is :func:`_session_core`'s, a frozen tab is left alone, and
    the write is recorded in *store*. Returns the badge, or ``None`` when there is
    nothing to key on. Fail-safe: the title push is detached and swallows
    its own errors.
    """
    badge = assign(iterm_session_id, folder=cwd)
    if not badge or not iterm_session_id:
        return None
    if session is None:
        _write_titles({iterm_session_id: title_core(badge, cwd)}, {}, _wait_marker(marker))
        return badge
    from . import config, session_names  # lazy

    if session_names.titles_frozen(session):
        return badge
    cfg = config.load_config()
    shown = role_symbol(session.session_id) or badge  # tp#1288
    titled = session if not cwd or cwd == session.cwd else dataclasses.replace(session, cwd=cwd)
    core = _session_core(titled, shown, cfg)  # tp#1366: a staff tab_name, the AIM words, the name
    plain: dict[str, str] = {}
    cas: dict[str, tuple[str, str]] = {}
    writes: list[tuple[str, str, str]] = []
    seeded = (
        session
        if session.iterm_session_id == iterm_session_id
        else dataclasses.replace(session, iterm_session_id=iterm_session_id)
    )
    bare: dict[str, str] = {}
    _plan_write(seeded, core, plain, cas, writes, bare=bare)
    wait_marker = _wait_marker(marker)
    seen = _write_titles(plain, cas, wait_marker, bare)
    if store is not None:
        _record_writes(store, writes, seen, wait_marker)
    return badge


def tab_owners(sessions: Iterable[Session]) -> list[Session]:
    """ONE session per iTerm tab — the one the tab is really showing.

    A tab outlives its sessions, so several rows may carry the same tab id; the owner is
    the row whose ``last_seen_pid`` is still running, then the most recently active.
    Writing a title per row instead made the tab flip between the rows' titles.
    """
    from .store import pid_alive  # lazy

    by_tab: dict[str, list[Session]] = {}
    for session in sessions:
        uuid = (session.iterm_session_id or "").split(":")[-1].strip().upper()
        if uuid:
            by_tab.setdefault(uuid, []).append(session)
    owners = []
    for rows in by_tab.values():
        rows.sort(
            key=lambda s: (not pid_alive(s.last_seen_pid), -s.last_response_at, -s.updated_at)
        )
        owners.append(rows[0])
    return owners


def sync_live(store: Store, *, marker: str | None = None) -> list[str]:
    """Ensure every non-done tracked session has a badge AND its iTerm tab shows it.

    For each tab carrying a session's ``iterm_session_id`` (its owner, see
    :func:`tab_owners`): claim a badge if missing (so *every* session gets a symbol) and
    push ``"<badge> <AIM words or leaf>"`` to its tab title, preserving any leading wait
    marker. This is the single convergence point the daemon runs every pass, ``ccc
    tab-symbol --sync`` runs on demand, and the TUI runs on each refresh — it heals tabs
    whose badge was assigned (or reshuffled by palette recycling) after the title was
    last set, which the ``cd``-driven zsh hook can never reach while a CLI holds the
    foreground. With no daemon loaded the TUI refresh is what keeps open tabs in sync
    with their rows.

    Every write after the first is compare-and-swap (:func:`_plan_write`); a frozen tab
    is never written. Returns the session ids that were badged.
    """
    from . import config, session_names  # lazy
    from .store import pid_alive  # lazy

    cfg = config.load_config()
    owners = tab_owners(s for s in store.list_sessions() if not s.done and s.iterm_session_id)
    wait_marker = _wait_marker(marker)
    plain: dict[str, str] = {}
    cas: dict[str, tuple[str, str]] = {}
    writes: list[tuple[str, str, str]] = []
    bare: dict[str, str] = {}
    badged: list[str] = []
    for session in owners:
        if session_names.titles_frozen(session):
            continue
        dead = bool(session.last_seen_pid) and not pid_alive(session.last_seen_pid)
        if dead and not read(session.iterm_session_id):
            # tp#1988: a row whose process is gone (its tab most likely closed) never
            # claims a NEW badge. Dozens of such rows outnumbered the palette, so every
            # pass stole the oldest live tab's badge and all tab titles kept rotating.
            continue
        badge = badge_for(session)
        if not badge:
            continue
        core = _session_core(session, badge, cfg)
        _plan_write(session, core, plain, cas, writes, bare=bare)
        badged.append(session.session_id)
    seen = _write_titles(plain, cas, wait_marker, bare)
    _record_writes(store, writes, seen, wait_marker)
    return badged


def badge_for_uuid(uuid: str) -> str | None:
    """The badge cached for the tab whose session UUID is *uuid* (any ``wNtNpN`` prefix).

    The cache key is the full ``$ITERM_SESSION_ID`` (``w0t3p0:UUID``) but the Python API
    only knows the UUID, and the ``wNtNpN`` part goes stale when a tab moves — so match
    on the UUID suffix and prefer the most recently written file.
    """
    if not uuid:
        return None
    paths = [p for p in cache_dir().glob(f"*_{uuid}") if p.is_file()]
    for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return None


def healed_title(title: str, badge: str | None) -> str | None:
    """*title* with *badge* in front, or None when it already starts with it.

    A different palette badge or agent symbol already leading the title (the tab's badge
    was recycled since the rename, or its session adopted or left a staff role) is
    replaced rather than stacked.
    """
    if not badge or title.startswith(badge):
        return None
    rest = title
    for other in known_badges():
        if rest.startswith(f"{other} "):
            rest = rest[len(other) + 1 :]
            break
    return f"{badge} {rest}"


_ROLE_TTL_SEC = 10.0
_role_by_uuid: dict[str, tuple[float, str | None]] = {}


def _role_symbol_for_uuid(uuid: str) -> str | None:
    """The agent symbol of the session owning the iTerm tab *uuid*, if it adopted a role.

    The heal watcher asks every 2 s per renamed tab, so the answer is cached for 10 s, and
    no store is opened at all while no session has a role binding.
    """
    import time  # pylint: disable=import-outside-toplevel

    from . import staffrole  # lazy

    now = time.monotonic()
    hit = _role_by_uuid.get(uuid)
    if hit is not None and hit[0] > now:
        return hit[1]
    symbol: str | None = None
    if staffrole.has_bindings():
        try:
            from .store import Store as _Store  # lazy

            with _Store() as store:
                session = store.session_for_tab_uuid(uuid)
            if session is not None and not session.done:
                symbol = role_symbol(session.session_id)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            symbol = None
    _role_by_uuid[uuid] = (now + _ROLE_TTL_SEC, symbol)
    return symbol


def _rename_with_badge(override: str, uuids: list[str]) -> str | None:
    """``ItermLink.retitle_overridden_tabs`` callback: the tab's agent symbol, else its badge.

    The agent symbol of the current session (*uuids[0]*) wins when it adopted a staff role
    (tp#1288); otherwise the badge of the tab's first badged session.
    """
    role = _role_symbol_for_uuid(uuids[0]) if uuids else None
    badge = role or next((b for b in map(badge_for_uuid, uuids) if b), None)
    return healed_title(override, badge)


WATCH_INTERVAL_SEC = 2.0
_WATCH_RETRY_SEC = 30.0
_WATCH_OP_TIMEOUT_SEC = 15.0


def heal_renamed_tabs_once() -> int:
    """One pass of :func:`watch`: badge every renamed tab now; tabs retitled (0 if offline,
    and 0 without touching iTerm2 under a non-iTerm launcher)."""
    import asyncio  # pylint: disable=import-outside-toplevel

    from . import terminal

    if not terminal.iterm_launcher():
        return 0
    from . import iterm_api  # pylint: disable=import-outside-toplevel

    api_link = iterm_api.CookieItermLink()

    async def _once() -> int:
        if not await asyncio.wait_for(api_link.reconnect(), _WATCH_OP_TIMEOUT_SEC):
            return 0
        return await asyncio.wait_for(
            api_link.retitle_overridden_tabs(_rename_with_badge), _WATCH_OP_TIMEOUT_SEC
        )

    try:
        return asyncio.run(_once())
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return 0


def watch(interval: float = WATCH_INTERVAL_SEC, *, iterations: int | None = None) -> int:
    """Keep the badge in front of every tab title the user renamed (``ccc tab-symbol -w``).

    ccc puts ``"<badge> <leaf>"`` into the session *name*; a tab renamed via iTerm's
    "Edit Tab Title" displays its title override instead, so the badge vanished. This
    loop holds one iTerm2 Python-API connection and every *interval* seconds prefixes
    the tab's badge onto any override lacking it. iTerm not running / no cookie → retry
    every 30 s. *iterations* bounds the loop (tests); None runs until killed. Under a
    non-iTerm launcher it never connects (nor imports the iTerm modules): it idles at the
    retry pace, so a resident launchd agent does not respawn in a loop.
    """
    import asyncio  # pylint: disable=import-outside-toplevel

    from . import terminal

    if not terminal.iterm_launcher():
        import time

        done = 0
        while iterations is None or done < iterations:
            done += 1
            time.sleep(_WATCH_RETRY_SEC)
        return 0
    from . import iterm_api  # pylint: disable=import-outside-toplevel

    link = iterm_api.CookieItermLink()

    async def _loop() -> None:
        done = 0
        try:
            while iterations is None or done < iterations:
                done += 1
                if not link.ready:
                    try:
                        ok = await asyncio.wait_for(link.reconnect(), _WATCH_OP_TIMEOUT_SEC)
                    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                        ok = False
                    if not ok:
                        await asyncio.sleep(_WATCH_RETRY_SEC)
                        continue
                try:
                    await asyncio.wait_for(
                        link.retitle_overridden_tabs(_rename_with_badge), _WATCH_OP_TIMEOUT_SEC
                    )
                except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                    await link.drop()  # closes the socket the timed-out op left (tp#1876)
                await asyncio.sleep(interval)
        finally:
            await link.drop()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_loop())
    return 0
