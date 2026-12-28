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
<leaf>"`` to the running tab's title as OSC 2 through the title composer
(:mod:`command_center.surface`, tp#3467 B8), which **keeps** the wait marker (state set by
``ccc tab-symbol -W on|off``) so a waiting tab is not reset.

Since tp#3467 B8 the cache key is the tab's surface-generation key (:func:`tab_key`: the
tty plus ``TERM_OPEN_ID`` or its session leader + start time), so a reused tty never
inherits a stale badge; rows from before it keep their ``$ITERM_SESSION_ID`` key.

Colored emoji are used (not ANSI-styled glyphs) so the *exact same character*
renders identically in the terminal table and the iTerm tab title — no separate
color channel to keep in sync.

A session that adopted an llm-staff role (``staff adopt -a <agent>``, tp#1288) shows its
agent's ``symbol:`` (agent.yaml, :mod:`command_center.staffrole`) INSTEAD of the tab's
badge — in the tab title and in its row alike (:func:`badge_for`, :func:`cell_for`). The tab
keeps its palette badge claimed underneath, so the title falls back to it when the binding
goes. :func:`known_badges` (palette + agent symbols) is what :func:`healed_title` strips, so
an agent symbol is never stacked on a badge.

The session row remembers the palette badge its tab was last confirmed to show
(:func:`stamp_badge`, read back by :func:`recorded_badge`), so the badge is still known
after the tab closed and its cache file was swept.

:func:`claim` is the stricter path a successor tab uses to take over a predecessor's
badge: it needs the lock and a fully readable cache, never evicts, publishes by atomic
replace and returns only a confirmed badge (None leaves the old claim as it was).
:func:`apply_inherit` drives it from the request a successful handoff staged in SQLite
(``badge_inherit``): a handed-over session's successor shows its predecessor's badge.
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
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

# The badge palette and the role-mark file live in the stdlib-only `rolemark` (the lean
# `ccc statusline` path, tp#1806); re-exported so `tabsymbol.PALETTE` & co. keep working.
from .rolemark import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    BADGES,
    PALETTE,
    badge_cache_dir,
    role_mark_dir,
    sync_role_mark,
)

if TYPE_CHECKING:
    from .badge_inherit import BadgeInherit
    from .config import Config
    from .models import Session
    from .store import Store

# The "waiting for input" marker that ``set-wait-marker.sh`` prepends to a
# tab title (overridable there via ``$CLAUDE_WAIT_MARKER``). The title-sync below
# preserves it, so seeding a badge never strips a session's "waiting" indicator.
_DEFAULT_WAIT_MARKER = "🔴 "
# The "this session is done" marker (``ccc tab-symbol -D on``, the done-marker Stop hook):
# same slot as the wait marker, the two exclude each other.
DONE_MARKER = "✅ "

# Visible width of a badge cell ("<emoji> "): emoji renders as 2 cells + 1 space.
# The no-badge fallback pads to the same width so folder names stay column-aligned.
_CELL_PAD = "   "


def cache_dir() -> Path:
    """Directory holding one ``<slug>`` file per tab (env-overridable for tests)."""
    return badge_cache_dir()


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


class ListingBadges:
    """One listing's badge memo: the repo symbol once per distinct cwd (tp#3541).

    A ``ccc ls`` / TUI frame renders thousands of rows over a few hundred folders, and
    :func:`symbol_for_repo` resolves each cwd through :func:`colors.short_folder` (a
    repo-resolver lookup with ``realpath``) — paid per ROW it was most of ``ccc ls``.
    The role bindings are listed once too (:func:`staffrole.bound_session_ids`), so a
    row whose session adopted no role skips its binding-file open. Build one per
    render and drop it afterwards: nothing is cached across renders, so a moved repo
    or a new adopt shows on the next frame exactly as before.
    """

    def __init__(self, root: str | None = None) -> None:
        self.root = root
        self._symbols: dict[str, str] = {}
        self._bound: frozenset[str] | None = None

    def repo_symbol(self, cwd: str) -> str:
        """:func:`symbol_for_repo` of *cwd* under this listing's root, memoized."""
        symbol = self._symbols.get(cwd)
        if symbol is None:
            symbol = self._symbols[cwd] = symbol_for_repo(cwd, self.root)
        return symbol

    def may_have_role(self, session_id: str | None) -> bool:
        """False when *session_id* holds no role binding (the directory is listed once)."""
        if not session_id:
            return False
        if self._bound is None:
            from . import staffrole  # lazy, like role_symbol

            self._bound = staffrole.bound_session_ids()
        return session_id in self._bound


def cell_for(  # pylint: disable=too-many-arguments
    iterm_session_id: str | None,
    cwd: str,
    *,
    live: bool = True,
    root: str | None = None,
    session_id: str | None = None,
    memo: ListingBadges | None = None,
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

    *memo* is the listing's :class:`ListingBadges` (its root wins over *root*): the
    per-repo symbol is then resolved once per distinct cwd, not once per row.
    """
    if memo is None:
        badge = (
            role_symbol(session_id)
            or (read(iterm_session_id) if live else None)
            or symbol_for_repo(cwd, root)
        )
    else:
        badge = (
            (role_symbol(session_id) if memo.may_have_role(session_id) else None)
            or (read(iterm_session_id) if live else None)
            or memo.repo_symbol(cwd)
        )
    return f"{badge} " if badge else _CELL_PAD


_SHAPE = {emoji: shape for emoji, shape, _color in BADGES}
_COLOR = {emoji: color for emoji, _shape, color in BADGES}


def _folder_path(directory: Path, own: str) -> Path:
    """Sidecar recording a tab's folder, so badges stay distinct *within* a folder."""
    return directory / f"{own}.dir"


@dataclasses.dataclass
class _Inventory:
    """The other tabs' claims: badge → holder keys, each badge's folder, files oldest-first."""

    holders: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    folder_of: dict[str, str] = dataclasses.field(default_factory=dict)
    files: list[tuple[Path, str]] = dataclasses.field(default_factory=list)

    @property
    def used(self) -> set[str]:
        """Every badge some other tab holds."""
        return set(self.holders)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _inventory(directory: Path, own: str, *, strict: bool) -> _Inventory | None:
    """Read every other tab's claim; *strict* → None when the directory or a claim is unreadable.

    Dot-names (``.lock``, temp files of :func:`_replace_text`) and ``.dir`` sidecars are
    not claims. An unreadable sidecar only loses the folder hint, never the claim.
    """
    inv = _Inventory()
    try:
        entries = list(directory.iterdir())
    except OSError:
        return None if strict else inv
    for entry in entries:
        if entry.name == own or entry.name.startswith(".") or entry.suffix == ".dir":
            continue
        if not entry.is_file():
            continue
        try:
            value = entry.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            continue  # swept between the listing and the read: no longer a claim
        except OSError:
            if strict:
                return None
            continue
        if not value:
            continue
        inv.holders.setdefault(value, []).append(entry.name)
        inv.files.append((entry, value))
        try:
            inv.folder_of[value] = (
                _folder_path(directory, entry.name).read_text(encoding="utf-8").strip()
            )
        except OSError:
            inv.folder_of.setdefault(value, "")
    inv.files.sort(key=lambda item: _mtime(item[0]))
    return inv


def _scan(directory: Path, own: str) -> _Inventory:
    """The other tabs' claims, skipping whatever cannot be read (ordinary assignment)."""
    return _inventory(directory, own, strict=False) or _Inventory()


def _scan_strict(directory: Path, own: str) -> _Inventory | None:
    """The other tabs' claims, or None if any of them cannot be read (:func:`claim`)."""
    return _inventory(directory, own, strict=True)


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


def _pick(
    used: set[str], folder_of: dict[str, str], folder: str, like: str | None = None
) -> str | None:
    """Most-distinct free badge, derived from *all* currently-open badges.

    Lexicographic preference (lowest count wins), so a new tab gets — if possible —
    a shape and a color that no open tab is already wearing:

    1. shape unused *in this folder*  — the same-folder guarantee badges exist for
    2. color unused in this folder
    3. with *like* (a badge the tab would rather wear but cannot): *like*'s color family,
       then *like*'s shape
    4. shape unused *globally* (across every open tab, any folder)
    5. color unused globally
    6. palette order (front-loaded for distinctness) as the final tiebreak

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
    like_color = _COLOR.get(like or "")
    like_shape = _SHAPE.get(like or "")
    return min(
        free,
        key=lambda b: (
            folder_shape.get(b[1], 0),
            folder_color.get(b[2], 0),
            like_color is not None and b[2] != like_color,
            like_shape is not None and b[1] != like_shape,
            global_shape.get(b[1], 0),
            global_color.get(b[2], 0),
            PALETTE.index(b[0]),
        ),
    )[0]


def _is_surface(name: str) -> bool:
    """True for a surface-generation claim (``tty-…``, tp#3467 B8), whose tab's liveness
    the process table can prove; an iTerm session id's cannot be from here."""
    return name.startswith("tty-")


def _reap_dead(directory: Path, inv: _Inventory, protected: set[str]) -> int:
    """Drop every surface claim (and ``.dir``) whose tab ONE ``ps`` read proves closed
    (:func:`surface.surface_gone`, tp#3515); returns how many went. The caller holds the
    lock. A claim in *protected* stays; an unreadable ``ps`` proves nothing, drops nothing."""
    from . import surface  # lazy: stdlib-only, read only when the palette is full

    candidates = [p for p, _v in inv.files if _is_surface(p.name) and p.name not in protected]
    if not candidates:
        return 0
    procs = surface.read_procs()
    reaped = 0
    for path in candidates:
        if not surface.surface_gone(path.name, procs):
            continue
        with contextlib.suppress(OSError):
            path.unlink()
            reaped += 1
        with contextlib.suppress(OSError):
            _folder_path(directory, path.name).unlink()
    return reaped


def _evict(directory: Path, inv: _Inventory, protected: set[str]) -> str | None:
    """Free the oldest evictable claim and return its badge, else None (nothing evictable).

    A claim in *protected* (slugs of tabs whose badge was or is being inherited) and a badge
    two files share are never taken: removing one holder of a shared badge would not free it.
    Nor is a surface claim (tp#3515): :func:`_reap_dead` already dropped the provably closed
    ones, so what is left is an open tab (or unprovable), and its badge stays its own.
    """
    for path, value in inv.files:
        if path.name in protected or len(inv.holders.get(value, ())) > 1:
            continue
        if _is_surface(path.name):
            continue
        try:
            path.unlink()
        except OSError:
            continue
        with contextlib.suppress(OSError):
            _folder_path(directory, path.name).unlink()
        return value
    return None


def assign(
    iterm_session_id: str | None,
    folder: str = "",
    *,
    protected: Iterable[str] | Callable[[], Iterable[str]] = (),
) -> str | None:
    """Return *iterm_session_id*'s badge, claiming the most-distinct free one if needed.

    Idempotent: a tab keeps its badge across ``cd``s. The chosen badge maximizes
    shape- then color-distinctness *among other tabs in the same folder* first (the
    whole point — same-folder sessions look as different as possible), then among
    **all** open tabs globally, so a new tab also prefers a shape and color no other
    tab is wearing; ties fall back to palette order. Claiming is serialized with a
    directory lock so two tabs
    opening at once never grab the same emoji. When the palette is globally
    exhausted the claims of provably closed tabs are dropped first (one ``ps`` read,
    tp#3515); still full, the oldest other tab's badge is reclaimed (its file removed, so
    that tab re-claims on its next ``cd``) — never a tab in *protected* (keys whose badge
    is inherited), a badge two tabs share, nor a surface claim (``tty-…``) whose tab is
    still open; with nothing evictable the tab gets no badge (None) rather than a
    duplicate or a live tab's badge. *folder* groups tabs (typically the cwd).
    *protected* may be a callable, read only when an eviction is due.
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
        inv = _scan(directory, own)
        existing = read(iterm_session_id)
        if existing in PALETTE:
            # Keep the badge, but refresh the folder sidecar (the tab may have cd'd).
            with contextlib.suppress(OSError):
                _folder_path(directory, own).write_text(folder, encoding="utf-8")
            return existing
        chosen = _pick(inv.used, inv.folder_of, folder)
        if chosen is None and inv.files:
            # Palette exhausted: free the claims of closed tabs first (tp#3515), else steal
            # the least-recently-touched evictable tab's badge (never an open surface's).
            keys = protected() if callable(protected) else protected
            guarded = {slug(key) for key in keys if key}
            if _reap_dead(directory, inv, guarded):
                inv = _scan(directory, own)
                chosen = _pick(inv.used, inv.folder_of, folder)
            if chosen is None:
                chosen = _evict(directory, inv, guarded)
            if chosen is None:
                return None
        if chosen is None:
            chosen = PALETTE[0]
        with contextlib.suppress(OSError):
            own_path.write_text(chosen, encoding="utf-8")
            _folder_path(directory, own).write_text(folder, encoding="utf-8")
        return chosen


def _replace_text(path: Path, text: str) -> None:
    """Publish *text* at *path* atomically (temp dot-file + ``os.replace``); raises OSError."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _own_claim(path: Path) -> str | None:
    """The badge file's value ("" when absent); None when it exists but cannot be read."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError:
        return None


def _choose(
    inv: _Inventory,
    existing: str,
    badge_pref: str | None,
    folder: str,
    sharer: str | None,
) -> str | None:
    """The badge :func:`claim` settles on (see there), or None for no badge."""
    if badge_pref and badge_pref in PALETTE:
        if all(holder == sharer for holder in inv.holders.get(badge_pref, [])):
            return badge_pref
    if existing in PALETTE:
        return existing
    return _pick(inv.used, inv.folder_of, folder, like=badge_pref)


def claim(
    key: str | None,
    badge_pref: str | None,
    folder: str = "",
    *,
    share_with: str | None = None,
) -> str | None:
    """Claim *badge_pref* for tab *key* if it is safe; return the confirmed badge, else None.

    The inheritance path: unlike :func:`assign` it never continues without the cache lock,
    never claims on a partial view of the other tabs (one unreadable claim → None), never
    evicts, and publishes by atomic replace, so every failure leaves the tab's previous
    claim untouched and returns None. The badge it settles on:

    * *badge_pref* when no other tab holds it, or only *share_with* (the predecessor's
      verified-live tab key: both tabs show it while both are open);
    * else the tab's own palette badge, if it already holds one;
    * else the most distinct free badge, preferring *badge_pref*'s colour family, then
      its shape (folder distinctness still ranks first); a full palette → None.
    """
    if not key:
        return None
    from .surface import dir_lock  # lazy: stdlib-only module

    directory = cache_dir()
    with dir_lock(directory) as locked:
        if not locked:
            return None
        return _claim_locked(directory, key, badge_pref, folder, share_with)


def _claim_locked(
    directory: Path, key: str, badge_pref: str | None, folder: str, share_with: str | None
) -> str | None:
    """:func:`claim`'s body; the caller holds *directory*'s lock."""
    own = slug(key)
    sharer = slug(share_with) if share_with else None
    inv = _scan_strict(directory, own)
    existing = _own_claim(directory / own)
    if inv is None or existing is None:
        return None
    chosen = _choose(inv, existing, badge_pref, folder, sharer)
    if chosen is None:
        return None
    if chosen != existing:
        try:
            _replace_text(directory / own, chosen)
        except OSError:
            return None
    with contextlib.suppress(OSError):  # the folder is a ranking hint, not the claim
        _replace_text(_folder_path(directory, own), folder)
    return chosen


def role_symbol(session_id: str | None) -> str | None:
    """The agent symbol of *session_id*'s adopted staff role, unless it is a palette badge."""
    from . import staffrole  # lazy

    symbol = staffrole.session_symbol(session_id)
    return symbol if symbol and symbol not in PALETTE else None


def inherit_protected(store: Store | None = None) -> Callable[[], set[str]]:
    """The lazy *protected* of :func:`assign`: the tab keys a badge inheritance holds on to.

    Read from *store* (else a store opened for it) only when an eviction is due; a store
    error protects nothing rather than failing the claim.
    """

    def keys() -> set[str]:
        try:
            if store is not None:
                return store.badge_inherit_keys()
            from .store import Store as _Store  # lazy

            with _Store() as opened:
                return opened.badge_inherit_keys()
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return set()

    return keys


def _claim(
    session: Session, key: str | None = None, store: Store | None = None
) -> tuple[str, str] | None:
    """``(palette badge claimed for the tab, symbol its title leads with)``, else None.

    The palette badge is what :func:`stamp_badge` records; the lead symbol is the agent's
    symbol of an adopted staff role, else that same badge. A handed-off session (its work
    moved to a successor) claims no NEW badge: it keeps the one its tab holds, if any.
    """
    key = key or tab_key(session)
    if session.handed_off_to and read(key) not in PALETTE:
        return None
    badge = assign(key, folder=session.cwd, protected=inherit_protected(store))
    if not badge:
        return None
    return badge, role_symbol(session.session_id) or badge


def badge_for(session: Session, key: str | None = None) -> str | None:
    """The symbol *session*'s tab title leads with: its agent's symbol, else the tab badge.

    The tab's palette badge is claimed either way (:func:`assign`, keyed by *key* or the
    session's :func:`tab_key`), so an adopted tab keeps its slot and falls back to it once
    the role binding is gone (tp#1288). A handed-off session gets no new badge.
    """
    claimed = _claim(session, key)
    return claimed[1] if claimed else None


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
    """The non-marker part of a tab title — ``"<badge> <leaf>"``, the badge in the same
    leading slot as the zsh hook's shell title; an active marker takes that slot
    (:func:`surface.compose`, tp#3593).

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


def tab_key(session: Session) -> str | None:
    """The key of *session*'s tab in every per-tab cache (badge, tab colour, title state).

    The surface-generation key the hook stamped (``term_surface``, tp#3467 B8: tty plus
    ``TERM_OPEN_ID`` or the tty's session leader + start time), so a reused tty never
    inherits a stale badge; a row from before it falls back to its ``$ITERM_SESSION_ID``
    (a UUID iTerm never reuses).
    """
    return session.term_surface or session.iterm_session_id or None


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


@dataclasses.dataclass(frozen=True)
class TitlePlan:
    """One tab title to write: the session, its tab key, the core and whether it is bare
    (a staff tab's ``tab_name``, written without the wait marker, tp#1366)."""

    session: Session
    key: str
    core: str
    bare: bool = False
    # The tab's palette badge behind the title (a staff tab's title leads with its
    # agent's symbol instead): what :func:`record_titles` stamps as badge history.
    badge: str = ""
    # The surface's claim revision read before the badge was claimed (None = unbound), and
    # whether this plan follows a claim change (``surface.Change.rev`` / ``bump``).
    rev: int | None = None
    bump: bool = False


def _plan(  # pylint: disable=too-many-arguments
    session: Session,
    key: str,
    core: str,
    badge: str = "",
    *,
    rev: int | None = None,
    bump: bool = False,
) -> TitlePlan:
    return TitlePlan(
        session, key, core, bare=core == staff_title(session), badge=badge, rev=rev, bump=bump
    )


def _claim_rev(key: str) -> int:
    """Surface *key*'s claim revision now: read it BEFORE claiming, plan with it."""
    from . import surface  # lazy

    return surface.load(key).rev


def tty_verified(session: Session) -> bool:
    """The registry identity check before a title reaches a tty (Codex r1 O7): the
    recorded claude incarnation still runs on the recorded tty (``termfocus``)."""
    from . import termfocus, terminal  # lazy: ps layer, only when a write is due

    return termfocus.check_incarnation(session, terminal.ps_table()).ok


def apply_titles(plans: Iterable[TitlePlan], *, force: bool = False) -> dict[str, str]:
    """Write each plan's core through the title composer (:func:`surface.apply`).

    The composer keeps the surface's wait marker, skips an unchanged title (unless
    *force*) and writes OSC 2 to the session's recorded tty only after
    :func:`tty_verified`. Returns ``{tab key: title the tab now shows}`` for every tab
    whose title is known to be on it — the only evidence :func:`record_titles` accepts.
    """
    from . import surface  # lazy

    shown: dict[str, str] = {}
    for plan in plans:
        session = plan.session
        title = surface.apply(
            plan.key,
            session.term_tty,
            surface.Change(core=plan.core, bare=plan.bare, rev=plan.rev, bump=plan.bump),
            backend=session.term_backend,
            force=force,
            guard=lambda s=session: tty_verified(s),  # type: ignore[misc]
        )
        if title:
            shown[plan.key] = title
    return shown


def _shows(title: str | None, core: str) -> bool:
    """True when the tab *title* shows *core*: it ends with *core*, or it is what the
    composer writes under a marker (tp#3593: the wait or done marker followed by *core*
    minus its leading badge, :func:`surface.strip_badge`)."""
    if not title or not core:
        return False
    if title.endswith(core):
        return True
    from . import surface  # lazy

    rest = surface.strip_badge(core)
    return (
        bool(rest) and title.endswith(rest) and title.startswith((_wait_marker(None), DONE_MARKER))
    )


def record_titles(store: object, plans: Iterable[TitlePlan], shown: dict[str, str]) -> None:
    """Stamp ``title_written``/``title_generation`` for each plan the tab now shows.

    Only a title the composer reports on the tab (*shown*) is recorded (tp#1988): a vetoed
    or failed write leaves the row's ``title_written`` as it was. The same evidence stamps
    the plan's palette badge as the row's badge history (:func:`stamp_badge`). Tolerates
    stand-in stores without a connection (unit tests of the title sync).
    """
    if getattr(store, "conn", None) is None:
        return
    from . import session_names  # lazy

    for plan in plans:
        if not _shows(shown.get(plan.key), plan.core):
            continue
        if plan.core != plan.session.title_written:
            session_names.record_title_write(
                store,  # type: ignore[arg-type]
                plan.session.session_id,
                plan.core,
            )
        stamp_badge(store, plan.session, plan.badge, plan.key)


def stamp_badge(store: object, session: Session, badge: str, gen: str) -> bool:
    """Record *badge* as *session*'s tab badge history, shown on the tab keyed *gen*.

    Call only once the tab's title write is confirmed (:func:`record_titles`). Writes
    nothing for a non-palette symbol (an agent symbol, the wait marker), an empty *gen* or
    an unchanged record, and only while the row is still bound to *gen* (its
    ``term_surface``, or for a row without one its ``$ITERM_SESSION_ID``): a row that moved
    to another tab since the plan was made keeps its history. The tab-release cleanup
    never clears the record. Store errors are swallowed (bookkeeping only, the next sync
    re-records). True when the row was written.
    """
    if badge not in PALETTE or not gen:
        return False
    if session.tab_badge == badge and session.tab_badge_gen == gen:
        return False
    conn = getattr(store, "conn", None)
    if conn is None:
        return False
    try:
        cur = conn.execute(
            "UPDATE sessions SET tab_badge = ?, tab_badge_gen = ? "
            "WHERE session_id = ? AND draft = 0 "
            "AND (term_surface = ? OR (term_surface = '' AND iterm_session_id = ?)) "
            "AND (tab_badge IS NOT ? OR tab_badge_gen IS NOT ?)",
            (badge, gen, session.session_id, gen, gen, badge, gen),
        )
        conn.commit()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        with contextlib.suppress(Exception):
            conn.rollback()
        return False
    return bool(cur.rowcount == 1)


def recorded_badge(session: Session, store: object | None = None) -> str | None:
    """The palette badge *session*'s tab last showed, from its badge history, else None.

    The history (``tab_badge``) outlives the tab binding and the badge cache. A row from
    before the history existed (``tab_badge`` NULL) is recovered once: when the first token
    of its ``title_written`` (a confirmed write) is a palette badge equal to the cache
    entry of its current tab key, that badge is the answer and, with *store*, is stamped
    so later reads no longer depend on the cache.
    """
    if session.tab_badge is not None:
        return session.tab_badge if session.tab_badge in PALETTE else None
    gen = tab_key(session)
    first = (session.title_written or "").split(" ", 1)[0]
    if not gen or first not in PALETTE or read(gen) != first:
        return None
    if store is not None:
        stamp_badge(store, session, first, gen)
    return first


def push_title(session: Session) -> str | None:
    """Re-title ONE session's tab now (after its AIM changed). No-op without a tab/badge.

    The user just changed the AIM (``ccc set-aim`` / ``/aim``), so the title is written
    even when the composer last wrote the same one (tp#1988: re-setting the AIM heals a
    drifted tab). Never touches a frozen tab (``session_names.titles_frozen``).
    Returns the title core the tab shows after the write, else None (done session, no
    tab, frozen tab, no badge, or the write did not happen) — so ``ccc set-aim`` can tell
    its caller whether the tab really shows the AIM (tp#2211).
    """
    key = tab_key(session)
    if session.done or not key:
        return None
    from . import config, session_names  # lazy

    if session_names.titles_frozen(session):
        return None
    cfg = config.load_config()
    rev = _claim_rev(key)
    claimed = _claim(session)
    if not claimed:
        return None
    plans = [_plan(session, key, _session_core(session, claimed[1], cfg), claimed[0], rev=rev)]
    shown = apply_titles(plans, force=True)
    from .store import Store  # lazy: the hook / CLI callers hold no store here

    try:
        with Store() as store:
            record_titles(store, plans, shown)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass  # bookkeeping only: the next sync re-records
    return plans[0].core if _shows(shown.get(key), plans[0].core) else None


def seed_title(
    key: str | None,
    cwd: str,
    *,
    session: Session,
    store: Store | None = None,
) -> str | None:
    """Claim this tab's badge (if unassigned) and seed its title with it (SessionStart).

    The title goes through the composer, so a tab already flagged "waiting" keeps its
    marker; a frozen tab is left alone and the write is recorded in *store*. Returns the
    badge, or ``None`` when there is nothing to key on.
    """
    if not key:
        return None
    rev = _claim_rev(key)
    badge = assign(key, folder=cwd, protected=inherit_protected(store))
    if not badge:
        return None
    from . import config, session_names  # lazy

    if session_names.titles_frozen(session):
        return badge
    cfg = config.load_config()
    shown_badge = role_symbol(session.session_id) or badge  # tp#1288
    titled = session if not cwd or cwd == session.cwd else dataclasses.replace(session, cwd=cwd)
    # tp#1366: a staff tab_name, the AIM words, the name
    plans = [_plan(session, key, _session_core(titled, shown_badge, cfg), badge, rev=rev)]
    shown = apply_titles(plans)
    if store is not None:
        record_titles(store, plans, shown)
    return badge


def _owner_key(session: Session) -> str:
    """The tab a row belongs to: its surface key, else its iTerm UUID (upper-cased)."""
    if session.term_surface:
        return session.term_surface
    return (session.iterm_session_id or "").split(":")[-1].strip().upper()


def tab_owners(sessions: Iterable[Session]) -> list[Session]:
    """ONE session per tab — the one the tab is really showing.

    A tab outlives its sessions, so several rows may carry the same tab key; the owner is
    the row whose ``last_seen_pid`` is still running, then the most recently active.
    Writing a title per row instead made the tab flip between the rows' titles.
    """
    from .store import pid_alive  # lazy

    by_tab: dict[str, list[Session]] = {}
    for session in sessions:
        owner = _owner_key(session)
        if owner:
            by_tab.setdefault(owner, []).append(session)
    owners = []
    for rows in by_tab.values():
        rows.sort(
            key=lambda s: (not pid_alive(s.last_seen_pid), -s.last_response_at, -s.updated_at)
        )
        owners.append(rows[0])
    return owners


def sync_live(store: Store, *, force: bool = False) -> list[str]:
    """Ensure every non-done tracked session has a badge AND its tab shows it.

    For each tab carrying a session's tab key (its owner, see :func:`tab_owners`): claim
    a badge if missing (so *every* session gets a symbol) and push ``"<badge> <AIM words
    or leaf>"`` through the title composer, which keeps the wait marker and skips an
    unchanged title. This is the single convergence point the daemon runs every pass,
    ``ccc tab-symbol --sync`` runs on demand, and the TUI runs on each refresh — it heals
    tabs whose badge was assigned (or reshuffled by palette recycling) after the title was
    last set, which the ``cd``-driven zsh hook can never reach while a CLI holds the
    foreground. A frozen tab is never written. Returns the session ids that were badged.

    *force* rewrites titles the composer already wrote, for a terminal that dropped them
    (a Ghostty config with a fixed ``title`` ignores OSC 2 until it is reloaded).

    A live tab whose session still has a ``pending`` badge inheritance (its tab was not
    known yet, or the attempt failed) retries it first (:func:`apply_inherit`; one batch
    read finds them all).
    """
    from . import config, session_names  # lazy
    from .store import pid_alive  # lazy

    cfg = config.load_config()
    owners = tab_owners(
        s for s in store.list_sessions(where="s.done = 0") if not s.done and tab_key(s)
    )
    inheriting = _inheriting(store)
    plans: list[TitlePlan] = []
    badged: list[str] = []
    for session in owners:
        key = tab_key(session) or ""
        dead = bool(session.last_seen_pid) and not pid_alive(session.last_seen_pid)
        if session.session_id in inheriting and not dead:
            _retry_inherit(store, session)
        if session_names.titles_frozen(session):
            continue
        if dead and not read(key):
            # tp#1988: a row whose process is gone (its tab most likely closed) never
            # claims a NEW badge. Dozens of such rows outnumbered the palette, so every
            # pass stole the oldest live tab's badge and all tab titles kept rotating.
            continue
        rev = _claim_rev(key)
        claimed = _claim(session, store=store)
        if not claimed:
            continue
        plans.append(
            _plan(session, key, _session_core(session, claimed[1], cfg), claimed[0], rev=rev)
        )
        badged.append(session.session_id)
    record_titles(store, plans, apply_titles(plans, force=force))
    return badged


def _inheriting(store: Store) -> set[str]:
    """The sessions with a ``pending`` badge inheritance (empty on a store error)."""
    try:
        return store.badge_inherit_successors()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return set()


def _retry_inherit(store: Store, session: Session) -> None:
    """:func:`apply_inherit` for the sync: a failure waits for the next pass."""
    with contextlib.suppress(Exception):
        apply_inherit(store, session)


def _inherit_badge(store: Store, request: BadgeInherit) -> str:
    """The badge *request* hands over: its staged history, else the predecessor's now
    (a history stamped since, or the one-time recovery of a pre-history row)."""
    if request.badge in PALETTE:
        return request.badge
    predecessor = store.get(request.predecessor)
    return (recorded_badge(predecessor, store) or "") if predecessor is not None else ""


def _live_sharer(store: Store, request: BadgeInherit, badge: str) -> str | None:
    """The predecessor's tab key when that tab is verifiably still open AND shows *badge*.

    Only then may the successor share the badge with it (both tabs open, e.g. a capped
    source); any doubt returns None and the badge counts as held by someone else.
    """
    pred_key = request.pred_key
    if not pred_key or not badge:
        return None
    predecessor = store.get(request.predecessor)
    if predecessor is None or predecessor.done or tab_key(predecessor) != pred_key:
        return None
    if read(pred_key) != badge or not tty_verified(predecessor):
        return None
    return pred_key


def apply_inherit(  # pylint: disable=too-many-return-statements  # one exit per guard
    store: Store, session: Session
) -> str | None:
    """Give *session*'s tab the badge its predecessor showed, per its staged request.

    The request (``badge_inherit``) is staged only by a successful handoff: the winning
    accept of a transfer or the settled ``start`` thread join. One indexed lookup when
    there is none. Under the badge cache lock the request is re-read and settled by a CAS,
    bound to the tab it is first applied on (a request whose tab is gone never repaints a
    later one: settled ``distinct``). The badge (:func:`claim`): free → taken; held only
    by the predecessor's verified-live tab → shared while both are open; held by anyone
    else → the tab keeps (or gets) a distinct badge near it, ``distinct``. A failed claim
    or a full palette leaves the request ``pending`` for the next sync. The title then
    goes through the composer with a bumped claim revision, so a title planned before the
    switch is rejected; a frozen tab keeps its title. Returns the settled state, else None.
    """
    from .badge_inherit import INHERIT_APPLIED, INHERIT_DISTINCT, INHERIT_PENDING
    from .models import now_ms
    from .surface import dir_lock

    key = tab_key(session)
    if not key or session.done:
        return None
    request = store.badge_inherit_pending(session.session_id)
    if request is None:
        return None
    badge = _inherit_badge(store, request)
    sharer = _live_sharer(store, request, badge)
    directory = cache_dir()
    with dir_lock(directory) as locked:
        if not locked:
            return None
        current = store.badge_inherit_row(request.successor, request.op_id)
        if current is None or current.state != INHERIT_PENDING:
            return None
        if current.dest_gen and current.dest_gen != key:
            settled = store.settle_badge_inherit(
                current, INHERIT_DISTINCT, current.dest_gen, now_ms()
            )
            return INHERIT_DISTINCT if settled else None
        rev = _claim_rev(key)
        chosen = _claim_locked(directory, key, badge or None, session.cwd, sharer)
        if chosen is None:
            return None
        state = INHERIT_APPLIED if chosen == badge else INHERIT_DISTINCT
        if not store.settle_badge_inherit(current, state, key, now_ms()):
            return None
    _title_inherited(store, session, key, chosen, rev)
    return state


def _title_inherited(store: Store, session: Session, key: str, badge: str, rev: int) -> None:
    """Re-title *session*'s tab after :func:`apply_inherit` changed its claim."""
    from . import config, session_names  # lazy

    if session_names.titles_frozen(session):
        return
    cfg = config.load_config()
    lead = role_symbol(session.session_id) or badge
    plans = [_plan(session, key, _session_core(session, lead, cfg), badge, rev=rev, bump=True)]
    record_titles(store, plans, apply_titles(plans))


def set_wait(  # pylint: disable=too-many-arguments
    tty: str,
    on: bool | None,
    *,
    marker: str | None = None,
    color: str = "",
    done: bool | None = None,
    key: str | None = None,
) -> str | None:
    """Set (or clear) the wait and/or done marker of the tab on *tty*, recompose its title.

    The hooks and the shell call this (``ccc tab-symbol -W on|off`` / ``-D on|off``)
    instead of writing a competing OSC 2: the markers are state of the title composer, so
    a marker racing ``ccc set-aim`` keeps both. *on* / *done* ``None`` leave that marker
    as it is; setting one clears the other (the wait marker wins when both are set). A set
    marker takes the badge's slot in the title, clearing it brings the badge back
    (tp#3593). *color* (a status colour name) goes to the launcher's ``color`` verb when
    ``launcher = "term-open"`` (best effort). *key* is the tab's surface key when the
    caller already resolved it (else :func:`surface.key_for_tty`). Returns the title now
    shown, else None.
    """
    from . import surface  # lazy

    key = key or surface.key_for_tty(tty)
    if not key:
        return None
    change = surface.Change(
        wait=None if on is None else (_wait_marker(marker) if on else ""),
        done=None if done is None else (DONE_MARKER if done else ""),
    )
    title = surface.apply(key, tty, change)
    if color:
        surface.set_status_color(key, tty, color)
    return title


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
