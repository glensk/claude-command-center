#!/usr/bin/env python3
"""Account-wide subscription usage snapshots — Claude Code's ``/usage`` and Codex.

Two providers, same two-window shape (a 5h session + a weekly window). Claude's
numbers arrive via the status-line JSON (captured by ``ccc statusline
--capture-usage``). Codex has two sources: the LIVE ChatGPT usage endpoint
(:func:`fetch_codex_usage` — the very numbers the *Settings → Usage* page shows,
authorized by the token in ``$CODEX_HOME/auth.json``, opt-in via ``codex_usage``) and,
as the offline fallback, the ``rate_limits`` block Codex writes onto each
``token_count`` event in its session rollout files (the windows are identified by their
duration, not primary/secondary position). Codex emits more than one block shape —
``limit_id: "codex"`` carries the windows, while short ``codex exec`` runs log a
windowless ``limit_id: "premium"`` block — so the reader skips windowless blocks and
scans back through enough files to find the freshest one with real data.
:func:`read_codex_usage` then serves whichever of the two is NEWER, so a live figure
never loses to a stale rollout event (and vice versa when the endpoint is unreachable).

Claude's data rides on every API response's ``anthropic-ratelimit-unified-{5h,7d}-*``
headers (``rate_limits.{five_hour,seven_day}.{used_percentage,resets_at}`` in the
status-line JSON). The account *totals* are global, but the snapshot in any given
session's status-line JSON only reflects **that session's last API response** — an
idle session keeps reporting a stale block (percentages and ``resets_at`` from days
ago) long after the window actually rolled. Since every concurrent session writes
the one shared ``usage.json`` every few seconds, a stale writer used to clobber a
fresh one and the card would flicker / show a past reset as "Resets now". So
:func:`write_usage` now **merges**: a live window's reset is always in the future,
so a ``resets_at <= now`` is discarded as stale, the one with the later reset wins,
and at an equal reset (idle sessions share the fixed weekly boundary) the higher
cumulative ``used_percentage`` wins so the card neither flickers nor reads
"Resets now". ``five_hour`` → the "Session:" bar, ``seven_day`` → the "Week:" bar.
Reset times are rendered
**relative** (``Session: Resets in 1h 4m``), embossed inside the bar and recomputed
each refresh; the TUI shows both providers' cards top-right of the detail pane.
"""

# pylint: disable=too-many-lines  # cohesive multi-provider usage module (Claude/Codex/Copilot)
from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first


import base64
import calendar
import contextlib
import hashlib
import json
import os
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.cells import cell_len

if TYPE_CHECKING:  # Rich Text is TUI-only: imported where a card is built (tp#3541)
    from rich.text import Text

from . import config, seat_rota, usagecache
from .codex_rollout import (
    _FIVE_HOUR_MINUTES,
    _SEVEN_DAY_MINUTES,
    _rollout_scan,
    _window_idle_at,
    latest_refusal,
    refusal_label,
    short_refusal_label,
)

# The status-line cache write lives in the stdlib-only `usagecache` (the lean
# `ccc statusline` path, tp#1806 B2); its helpers are re-exported here so every
# `usage._flock` / `usage._atomic_write_json` caller keeps working.
from .usagecache import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    _OAUTH_AUTHORITY_SEC,
    _atomic_write_json,
    _flock,
    _int_field,
    _load_json_dict,
)

# Statuses that mean a job is actively doing work — while any tracked session is in one
# of these the *expensive* usage fetch (currently only Copilot's ``gh`` billing call)
# switches to its shorter "active" throttle so the card tracks reality more closely. Kept
# as raw string values (not a ``models`` import) to keep this low-level module decoupled;
# a test asserts they stay in lock-step with ``models.Status.{WORKING,SNOOZED}``.
_ACTIVE_STATUS_VALUES = frozenset({"working", "snoozed"})


def has_active_work(status_values: Iterable[str]) -> bool:
    """True if any status value marks a session actively working (WORKING or SNOOZED)."""
    return any(value in _ACTIVE_STATUS_VALUES for value in status_values)


def adaptive_interval(idle_sec: float, active_sec: float, *, active: bool) -> float:
    """Pick a refresh cadence: the shorter *active_sec* while a job works, else *idle_sec*.

    A non-positive or not-actually-shorter *active_sec* is ignored (falls back to
    *idle_sec*), so a misconfigured active value can only ever make refreshes *more*
    frequent, never less — and setting it to ``0`` cleanly disables the speed-up.
    """
    if active and 0 < active_sec < idle_sec:
        return active_sec
    return idle_sec


# Bar look — a "used" portion on a dark slate track, the relative reset embossed inside
# the bar, percentage flush-right. The two Claude cards colour each bar from *its own*
# usage (green/orange/red thresholds, see _fill_for_pct); Codex and Copilot keep a single
# flat brand fill. A card row (see _bar_row) is exactly _CARD_INNER_WIDTH wide and the
# percentage butts directly against the bar's end — no gap between the two — so the bar
# takes _CARD_INNER_WIDTH minus the percentage's own width. _BAR_WIDTH is only the
# fallback for a bare _bar() with no percentage after it; it still comfortably holds the
# longest embossed label ("Week: Resets in 6d 23h 59m" = 26 chars).
_BAR_WIDTH = 27
# Content width inside a usage card: the CSS min-width is 38, minus the round border
# (1 each side) and the 0 1 padding (1 each side) = 34. Keep in sync with the #usage*
# rules in views/tui.py.
_CARD_INNER_WIDTH = 34
# The Claude card's Session row when a fresh snapshot carries no 5-hour window: the
# /usage endpoint reported none (``five_hour: null``), so a bare dash would read as a
# fetch gap (tp#1475). Fits _CARD_INNER_WIDTH after "Session: ".
CLAUDE_NO_SESSION_LABEL = "no 5h limit reported"
_FILL_COLOR = "#b3b0f0"  # legacy flat Claude fill (light periwinkle) — kept as the _bar/
# _section default; the Claude cards now colour per-bar via _fill_for_pct (below).
# Per-bar Claude fills, chosen from each bar's own usage percentage (see _fill_for_pct):
_FILL_GREEN = "#3fb950"  # 0–65% used (healthy)
_FILL_ORANGE = "#d29922"  # 66–85% used (warning)
_FILL_RED = "#f85149"  # 86–100% used (critical)
_CODEX_FILL = "#19c37d"  # Codex "used" portion (OpenAI green) — distinguishes the two cards
_COPILOT_FILL = "#a371f7"  # GitHub Copilot accent (violet) — third card's border + figure
_TRACK_COLOR = "#3b3f5c"  # remaining (dark slate)
_PCT_STYLE = "#c8c8d8"
_LABEL_STYLE = "bold #d7d7e6"
_RESET_STYLE = "grey58"
_CLAUDE_ACCENT = "#ffaf00"  # private Claude card's gold border — its reset-label colour
_CLAUDE_WORK_ACCENT = "#6cb6ff"  # work Claude card's blue border/reset colour (same product)
# Antigravity has no usage card, but `ccc quota` names its two rungs and `ai routing`
# paints the same rungs, so the accents live here with the rest of the palette. Olive-lime
# is the colour agy's OWN /usage panel draws its bars in; the second budget warms it
# towards amber, near enough to read as the same product and far enough from Codex green.
_AGY_ACCENT = "#a6be3a"
_AGY_GPT_ACCENT = "#c9a93e"
# Muse Code has no card either; `ccc quota` paints its row in the magenta end of Meta
# AI's gradient — the one hue the palette had left that is neither a blue (the work
# Claude seat), a green (Codex), a violet (Copilot) nor a yellow-olive (Antigravity).
_MUSE_ACCENT = "#e0529a"
# The OpenCode Zen seats (free / priv) have no card either: teal-cyan, the last hue
# free of the blues (work Claude), greens (Codex), violet (Copilot), olives (Antigravity)
# and magenta (Muse). Both rungs wear it since 2026-09-23 (tp#392): the free tier is a
# ladder rung like any other, and `ai ladders` paints rungs by provider family.
_OPENCODE_ACCENT = "#39c5cf"
# Reset text is embossed onto the bar: over the bright filled portion it is drawn dark,
# over the dark track it takes the card's accent colour (so it both matches the box and
# stays legible). The bar's fill/track colours remain as each glyph's background, so usage
# is still fully visible behind the text.
_OVERLAY_ON_FILL = "#11131f"  # dark glyphs over the bright "used" portion

# read_codex_usage scans at most this many newest rollout files for a *usable*
# rate_limits block before giving up, and caches the merged result on every scanned
# file's fingerprint. Kept generous because short ``codex exec`` runs (the ones ccc itself
# spawns for short-aim/delegate) log a windowless ``limit_id: "premium"`` block and
# nothing else, so dozens of them can pile up newer than the freshest interactive
# session that actually carries the 5h/weekly windows — observed >25 deep. Each file
# is read tail-first once per process (``codex_rollout._rollout_evidence``, tp#2513),
# so a deep scan stays cheap (a cold pass reads only each file's tail).
_CODEX_SCAN_LIMIT = 200
# ``(path, st_dev, st_ino, st_size, st_mtime_ns)`` of one file; all zero when it is absent.
_FileKey = tuple[str, int, int, int, int]
_NO_FILE: _FileKey = ("", 0, 0, 0, 0)
# CODEX_HOME (as a string) -> (cache key, parsed snapshot). Keyed per home because the
# TUI renders two Codex cards from two homes on the same tick, and a single slot would
# then miss on every one of them. Each key is the fingerprint of EVERY scanned rollout
# file plus the live cache file's, so ANY new data invalidates it and nothing else does.
_codex_cache: dict[str, tuple[tuple[_FileKey, ...], Usage | None]] = {}

# The live ChatGPT usage endpoint — exactly what the web *Settings → Usage* page reads.
# Authorized by the ChatGPT OAuth access token Codex stores in ``$CODEX_HOME/auth.json``
# (``tokens.access_token`` + ``tokens.account_id``; the token is a JWT valid ~10 days and
# `codex` itself refreshes it whenever it runs). Never logged or printed.
_WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
# Windows are identified by their DURATION, never by primary/secondary position — the
# same rule the rollout reader follows (Codex has been seen putting the weekly window in
# ``primary``). Anything of another length is ignored rather than guessed at.
_WHAM_FIVE_HOUR_SEC = 5 * 3600
_WHAM_SEVEN_DAY_SEC = 7 * 86400
# The two Codex rows' window lengths, in ``_render_card``'s ``(session, week)`` order.
_CODEX_IDLE_WINDOW_SEC = (_WHAM_FIVE_HOUR_SEC, _WHAM_SEVEN_DAY_SEC)
# JSON-RPC ids for the ``codex app-server`` fallback (see _fetch_codex_usage_appserver).
_APPSERVER_INIT_ID = 1
_APPSERVER_LIMITS_ID = 2
_APPSERVER_TIMEOUT_SEC = 20
# Default HTTP timeout for the live Codex usage endpoint. A caller fetching inside a
# budget (the Codex runner's best-effort refresh, plan D6) passes a smaller one; below
# _APPSERVER_TIMEOUT_SEC the 401/403 app-server fallback cannot finish within it and is
# skipped rather than started.
_WHAM_TIMEOUT_SEC = 15.0
# (auth.json path, mtime_ns) -> the account e-mail parsed out of its id_token JWT. The
# TUI asks for both cards' titles on every 5 s tick, so the decode is memoized on the
# file's own mtime and re-runs only when `codex login` rewrites it.
_codex_email_cache: dict[tuple[str, int], str | None] = {}

# Claude's OAuth usage endpoint — the same numbers `claude` shows in `/usage`, with
# authoritative window boundaries the status-line ``rate_limits`` payload can lag behind
# (see :func:`fetch_claude_usage`). Fetched out-of-band per account.
_OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
_OAUTH_BETA_HEADER = "oauth-2025-04-20"

# Ceiling on a persisted 429 backoff. The OAuth usage endpoint has been seen to answer a
# 429 with a very large ``Retry-After`` (observed 3357 s, and it can be larger); we honour
# the server's wait but never longer than this, so a bogus/huge value cannot wedge the
# fetch for hours. See :func:`fetch_claude_usage` + :func:`claude_usage_stale`.
_OAUTH_BACKOFF_CAP_SEC = 7200

# Session/Week staleness for the two Claude cards, keyed on ``Usage.captured_at`` (the
# last time ANY live session under that account talked to the API, or an OAuth fetch
# ran — whichever is more recent). Past this age the figure predates its own window's
# lifetime, so it is no longer a trustworthy reading of "usage right now": the bar is
# replaced with a bare "?%" (see :func:`_section`) instead of a colour that implies
# live data. Thresholds mirror each window's own duration — a 5h-old session figure or
# a 7d-old weekly figure is stale almost by definition.
_SESSION_STALE_AFTER_SEC = 5 * 3600
_WEEK_STALE_AFTER_SEC = 7 * 86400


@dataclass
class Window:
    """One rate-limit window (the 5-hour session or the 7-day week)."""

    used_percentage: float
    resets_at: int  # Unix epoch seconds when the window resets


@dataclass
class Usage:  # pylint: disable=too-many-instance-attributes  # flat snapshot record
    """A captured snapshot of the account's rate-limit windows."""

    captured_at: int  # Unix epoch seconds when ccc recorded it
    five_hour: Window | None
    seven_day: Window | None
    # Epoch seconds of the last *successful* OAuth fetch that produced this snapshot (0 on
    # status-line captures and Codex snapshots). :mod:`park` judges the freshness of an
    # exhausted-window verdict by it.
    oauth_fetched_at: int = 0
    # Codex only: non-empty when Codex is REFUSING calls for a reason that is not a
    # window — today `workspace_owner_credits_depleted`. The windows above stay whatever
    # the last successful call reported, so without this the card shows healthy headroom
    # while nothing works. See :func:`codex_rollout.latest_refusal`.
    blocked_reason: str = ""
    blocked_at: int = 0  # epoch seconds of the refusal that set ``blocked_reason``
    # Codex only: True when the windows came from the LIVE usage endpoint
    # (:func:`fetch_codex_usage`) rather than a rollout file. The blocked banner says
    # so — live figures need no "these numbers are N old" caveat.
    live: bool = False
    email: str = ""  # account the figures belong to (live payload / auth.json JWT)
    plan_type: str = ""  # e.g. "team" / "plus" — as reported by the live payload
    # Codex/rollout only: the newest ``rate_limits`` event carried a non-null window
    # whose duration could not be determined, so the figures below may be missing a
    # window entirely. ROUTING ignores it (an unmeasurable seat stays runnable —
    # fail-open), the offload gate fails CLOSED on it (plan D4). Live snapshots, whose
    # windows are duration-labelled by the endpoint itself, never set it.
    malformed: bool = False

    def is_empty(self) -> bool:
        return self.five_hour is None and self.seven_day is None

    @property
    def blocked(self) -> bool:
        """True when the provider refuses calls regardless of what the windows say."""
        return bool(self.blocked_reason)


def codex_exhausted_window(
    snapshot: Usage | None, now: int | None = None
) -> tuple[str, Window] | None:
    """The exhausted live Codex window, matching ``codex-in-claude.py``'s preflight.

    A window counts only when it is still live (``resets_at`` in the future) and is
    at least 100% used. Stale snapshots whose reset already passed do not block. If
    both windows are exhausted, return the most-consumed one, which is the same
    "most consumed live window" signal used by the Codex delegate quota preflight.
    """
    if snapshot is None:
        return None
    now = int(time.time()) if now is None else now
    live = [
        (label, win)
        for label, win in (("5h", snapshot.five_hour), ("weekly", snapshot.seven_day))
        if win is not None and win.resets_at > now and win.used_percentage >= 100.0
    ]
    if not live:
        return None
    return max(live, key=lambda item: item[1].used_percentage)


def _account_config_dir(account: str) -> Path:
    """Resolved config dir for *account* (falls back to ``claude_home()``).

    The account's dir is the input to its usage-cache hash. Looked up in
    :func:`config.claude_config_dirs`; an unconfigured label (including the default
    ``private`` when the user has remapped the account set) degrades to
    ``claude_home()`` so the hash stays deterministic — a mismatch there simply makes
    :func:`read_usage` refuse, which is the intended fail-closed behaviour.
    """
    return config.claude_config_dirs().get(account) or config.claude_home()


def _account_hash(account: str) -> str:
    """8-hex ``sha256`` of the account's resolved config dir — keys the usage cache."""
    return usagecache._account_hash(_account_config_dir(account))


def _usage_path(account: str = "private") -> Path:
    """Per-account usage-cache path (:func:`usagecache._usage_path`).

    The default account (label ``private``) keeps the back-compat ``usage.json``; any
    other label writes ``usage-<label>-<hash8>.json`` (``hash8`` = the account's config
    dir hash), so two accounts never share a file and label reuse never collides.
    """
    base = config.app_home()
    if account == "private":
        return base / "usage.json"
    return usagecache._usage_path(base, account, _account_config_dir(account))


# Temp files this module strands when a writer is killed mid-write. Enumerated rather
# than a generic ``*.json.*.tmp`` glob so a future unrelated JSON writer in this
# directory cannot silently join the deletion set. Every OTHER temp producer in the
# repo uses a fixed name (``futuresync``/``mirrors``: ``<name>.tmp``; ``resume``:
# ``resume_queue.tmp``; ``install``: ``.ccc-tmp-*``) or another directory.
_TEMP_PATTERNS = (
    "usage.json.*.tmp",
    "usage-*.json.*.tmp",
    "copilot_usage.json.*.tmp",
    "copilot_usage.attempt.*.tmp",  # claim_copilot_refresh's attempt stamp
    "codex_usage-*.json.*.tmp",  # the per-CODEX_HOME live-usage caches
    # :mod:`.quota`'s observed-rejection store writes through _atomic_write_json too, so a
    # killed writer strands the same shape of orphan here.
    "cooldowns.json.*.tmp",
    # codex_rollout's persistent rollout evidence manifest (tp#2513).
    "codex-rollout-evidence-v1.json.*.tmp",
)
# A live temp exists for well under a millisecond, so an hour is ~7 orders of margin.
_TEMP_MAX_AGE_SEC = 3600


def sweep_stale_temps(now: float | None = None, *, max_age_sec: int = _TEMP_MAX_AGE_SEC) -> int:
    """Reclaim orphaned ``mkstemp`` temps left by a killed writer. Returns the count.

    Only files older than *max_age_sec* are removed, so a concurrently running writer's
    temp is never touched. The mtime reference is conservative in the right direction:
    ``mkstemp`` stamps it at creation and the flush at ``close()`` advances it, so age is
    measured from the most recent write.
    """
    now = time.time() if now is None else now
    home = config.app_home()
    removed = 0
    for pattern in _TEMP_PATTERNS:
        try:
            candidates = list(home.glob(pattern))
        except OSError:
            continue
        for tmp in candidates:
            try:
                if now - tmp.stat().st_mtime < max_age_sec:
                    continue
                tmp.unlink()
            except OSError:
                continue
            removed += 1
    return removed


def _window(raw: object) -> Window | None:
    """A cache/payload window dict as a :class:`Window` (``usagecache._window``)."""
    win = usagecache._window(raw)
    return None if win is None else Window(used_percentage=win[0], resets_at=win[1])


def _window_dict(win: Window | None) -> dict | None:
    """Serialize a :class:`Window` to its cache-JSON shape (``None`` stays ``None``)."""
    if win is None:
        return None
    return {"used_percentage": win.used_percentage, "resets_at": win.resets_at}


def _full_since(prev: dict | None, windows: dict[str, Window | None], now: int) -> dict[str, int]:
    """``{window: epoch}`` of the first full capture per window (:func:`usagecache._full_since`)."""
    plain = {
        name: None if win is None else (win.used_percentage, win.resets_at)
        for name, win in windows.items()
    }
    return usagecache._full_since(prev, plain, now)


def full_since(account: str, window: str) -> int:
    """Epoch seconds since which *account*'s *window* has read full (0 = unknown/not full)."""
    data = _read_validated(account)
    stored = data.get("full_since") if data else None
    return _int_field(stored if isinstance(stored, dict) else None, window)


def write_usage(rate_limits: object, *, account: str = "private", now: int | None = None) -> bool:
    """Merge a ``rate_limits`` snapshot into *account*'s cache; ``True`` if written.

    Skips writing when neither window is present so an empty payload (rate_limits
    is absent until the first API response of a session) never clobbers a good
    snapshot. The whole read-merge-write runs under a per-account ``flock`` so the
    concurrent statuslines of every live session (each calling this every few seconds)
    cannot interleave. Each window is merged against the persisted one via
    :func:`usagecache._merge_window` — a stale writer (past/older ``resets_at``, or a
    lower cumulative percentage at the same reset) can neither pull the snapshot
    backward, persist a past reset that would render as "Resets now", nor flip-flop the
    percentage. Merging stays strictly WITHIN one account (the prior read is scoped to
    *account*). The payload stamps the account's ``config_dir_hash`` so a later reader
    can refuse a snapshot left by a different config dir under the same label. Returns
    ``False`` when nothing live survives the merge. Never raises.

    The OAuth-only fields (``oauth_fetched_at`` + ``oauth_backoff_until``)
    are PRESERVED verbatim from the stored snapshot: status-line payloads never carry them,
    so clobbering them to None/0 on every 3-second status-line write would erase what
    :func:`fetch_claude_usage` fetched (or the 429 backoff it recorded). While the stored
    ``oauth_fetched_at`` is fresh (within :data:`_OAUTH_AUTHORITY_SEC`) the merge treats the
    stored windows as authoritative — see :func:`usagecache._merge_window`'s re-pin guard.

    The merge itself is :func:`usagecache.write_usage` (stdlib, shared with the lean
    status line); this resolves the app home and the account's config dir.
    """
    if not isinstance(rate_limits, dict):
        return False
    return usagecache.write_usage(
        rate_limits,
        account=account,
        app_home=config.app_home(),
        account_dir=_account_config_dir(account),
        now=now,
    )


def _read_validated(account: str) -> dict | None:
    """Load + hash-validate *account*'s cache dict, or ``None`` if absent/refused.

    **Refuses on config-dir-hash mismatch**: if the stored ``config_dir_hash`` is
    present and differs from the account's expected hash the snapshot belonged to a
    DIFFERENT config dir (label reuse), so return ``None``. A hashless payload (a
    pre-existing ``usage.json``) is accepted for the default ``private`` account only.
    Shared by :func:`read_usage`, :func:`oauth_fetched_at`, and :func:`write_usage`'s
    merge so all three honour the same fail-closed rule (:func:`usagecache._read_validated`).
    """
    return usagecache._read_validated(config.app_home(), account, _account_config_dir(account))


def read_usage(account: str = "private") -> Usage | None:
    """Load *account*'s last persisted snapshot, or ``None`` if absent/unreadable.

    Falls back to the "start a turn to populate" placeholder on a config-dir-hash
    mismatch (see :func:`_read_validated`) instead of serving another account's numbers.
    """
    data = _read_validated(account)
    if data is None:
        return None
    return Usage(
        captured_at=_int_field(data, "captured_at"),
        five_hour=_window(data.get("five_hour")),
        seven_day=_window(data.get("seven_day")),
        oauth_fetched_at=_int_field(data, "oauth_fetched_at"),
    )


def oauth_fetched_at(account: str = "private") -> int:
    """Epoch seconds of *account*'s last authoritative OAuth fetch (0 = never/refused).

    Keyed separately from ``captured_at`` (which the status line bumps every few seconds):
    fetch staleness must track the OAuth fetch alone — see :func:`claude_usage_stale`.
    """
    return _int_field(_read_validated(account), "oauth_fetched_at")


def oauth_backoff_until(account: str = "private") -> int:
    """Epoch seconds until which *account*'s OAuth fetch is backing off (0 = none).

    Persisted by :func:`fetch_claude_usage` when a fetch fails with a large-``Retry-After``
    429, and cleared on the next successful fetch. While ``now`` is before this value
    :func:`claude_usage_stale` reports the cache as *fresh*, so neither the daemon nor the
    TUI re-attempts a rate-limited endpoint until the server-given time has passed.
    """
    return _int_field(_read_validated(account), "oauth_backoff_until")


# --- Claude OAuth usage endpoint (the /usage numbers) ---
#
# The status-line ``rate_limits`` payload carries ``five_hour`` + ``seven_day`` as each
# session last saw them; the authoritative window boundaries come from the account's
# OAuth usage endpoint, fetched out-of-band per account — the same out-of-band pattern
# the Copilot card uses.
# The fetch is throttled (:func:`claude_usage_stale`) and run by the daemon and a detached
# ``ccc claude-usage`` spawn, never on the render path; :func:`read_usage` only reads cache.


def _iso_to_epoch(value: object) -> int:
    """Parse an ISO-8601 ``resets_at`` string to int epoch seconds (raises on garbage)."""
    return int(datetime.fromisoformat(str(value)).timestamp())


def _oauth_window(raw: object) -> Window | None:
    """One OAuth-endpoint window (``utilization`` float + ISO ``resets_at``)."""
    if not isinstance(raw, dict):
        return None
    pct = raw.get("utilization")
    resets = raw.get("resets_at")
    if pct is None or resets is None:
        return None
    try:
        return Window(used_percentage=float(pct), resets_at=_iso_to_epoch(resets))
    except (TypeError, ValueError):
        return None


def _parse_oauth_usage(data: object, now: int) -> Usage | None:
    """Build a :class:`Usage` from an OAuth ``/usage`` response; ``None`` if unusable.

    Uses the top-level ``five_hour`` / ``seven_day`` for the two main windows (any
    model-scoped ``limits[]`` entries are ignored). Returns ``None`` when neither main
    window parses (so a garbage body never overwrites a good cache). Pure —
    no network — so tests exercise it directly.
    """
    if not isinstance(data, dict):
        return None
    five = _oauth_window(data.get("five_hour"))
    seven = _oauth_window(data.get("seven_day"))
    if five is None and seven is None:
        return None
    return Usage(
        captured_at=now,
        five_hour=five,
        seven_day=seven,
    )


def _keychain_oauth_token(account: str) -> str | None:  # pylint: disable=too-many-return-statements
    """The account's Claude OAuth access token from the macOS Keychain, or ``None``.

    Service name follows Claude Code's own rule: ``"Claude Code-credentials"`` for the
    DEFAULT account (its configured dir equals :func:`config.claude_home`), else
    ``"Claude Code-credentials-<hash8>"`` where ``<hash8>`` is :func:`_account_hash`. The
    secret payload is JSON; the token is at ``claudeAiOauth.accessToken``. If
    ``claudeAiOauth.expiresAt`` (epoch MILLISECONDS) is already in the past the token is
    skipped (returns ``None``): a live session will refresh it — we NEVER run an OAuth
    refresh ourselves. Best-effort: any failure returns ``None``. The token is never
    logged or printed.
    """
    if _account_config_dir(account) == config.claude_home():
        service = "Claude Code-credentials"
    else:
        service = f"Claude Code-credentials-{_account_hash(account)}"
    try:
        raw = subprocess.run(  # noqa: S603
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    data = usagecache.loads_dict(raw)
    oauth = data.get("claudeAiOauth") if data is not None else None
    if not isinstance(oauth, dict):
        return None
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        return None
    try:
        if int(oauth.get("expiresAt", 0)) <= int(time.time() * 1000):
            return None  # expired — a live session refreshes it; we never do
    except (TypeError, ValueError):
        return None
    return token


def _get_oauth_usage_body(token: str) -> tuple[str | None, int]:
    """GET the OAuth usage endpoint body as ``(body, retry_after)`` (never raises).

    Returns ``(body, 0)`` on success. A 429 whose ``Retry-After`` is small (≤ 10 s) is
    slept off and retried ONCE — the endpoint rate-limits tightly enough that fetching two
    accounts back-to-back can trip it (observed ``retry-after: 2``). A 429 carrying a
    parseable ``Retry-After`` > 10 s returns ``(None, retry_after)`` so the caller can
    persist a backoff instead of hammering; every other failure returns ``(None, 0)`` and
    the caller's throttle owns the next attempt.
    """
    # Imported here: urllib.request pulls http.client + email, which ccc ls never needs.
    from urllib.request import Request, urlopen  # pylint: disable=import-outside-toplevel

    req = Request(  # noqa: S310  # fixed https:// endpoint
        _OAUTH_USAGE_URL,
        headers={"Authorization": f"Bearer {token}", "anthropic-beta": _OAUTH_BETA_HEADER},
    )
    for attempt in range(2):
        try:
            with urlopen(req, timeout=15) as resp:  # noqa: S310  # fixed https://
                return resp.read().decode("utf-8"), 0
        except urllib.error.HTTPError as err:
            if err.code == 429:
                try:
                    retry_after = int(err.headers.get("retry-after", ""))
                except (TypeError, ValueError):
                    return None, 0
                if attempt == 0 and 0 <= retry_after <= 10:
                    time.sleep(retry_after or 1)
                    continue
                return (None, retry_after) if retry_after > 10 else (None, 0)
            return None, 0
        except (urllib.error.URLError, OSError, ValueError):
            return None, 0
    return None, 0


def _persist_oauth_backoff(account: str, until: int) -> None:
    """Persist ``oauth_backoff_until`` into *account*'s cache, preserving every other field.

    Called when a fetch fails with a large-``Retry-After`` 429: it records the server-given
    wake time (see :func:`claude_usage_stale`) while leaving every other stored field
    verbatim (windows, ``captured_at``, ``oauth_fetched_at``,
    ``config_dir_hash``). When the cache file does not exist yet a minimal payload (the
    account's ``config_dir_hash`` + the backoff) is written. Runs under the same per-account
    ``flock`` :func:`write_usage` uses; never raises.
    """
    path = _usage_path(account)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _flock(path.with_name(path.name + ".lock")):
            payload = dict(_read_validated(account) or {})
            payload["config_dir_hash"] = _account_hash(account)
            payload["oauth_backoff_until"] = until
            _atomic_write_json(path, payload)
    except OSError:
        pass


def fetch_claude_usage(account: str, now: int | None = None) -> Usage | None:
    """Fetch *account*'s Claude ``/usage`` from the OAuth endpoint and cache it; ``None``
    on any failure.

    Token from the Keychain (:func:`_keychain_oauth_token`) → HTTPS GET the OAuth usage
    endpoint → :func:`_parse_oauth_usage`. On success the snapshot is written as an
    **AUTHORITATIVE REPLACE** (not a :func:`_merge_window` merge) under the same
    per-account ``flock`` :func:`write_usage` uses, stamping ``config_dir_hash``,
    ``captured_at=now`` and ``oauth_fetched_at=now``.

    Why REPLACE, not merge: Anthropic can rebase a window boundary BACKWARD (observed at
    a model rollout — the private weekly boundary moved Jul 15 → Jul 11), and
    :func:`_merge_window`'s later-reset-wins rule would pin the stale (further-future)
    boundary forever. This periodic authoritative replace self-heals it; the companion
    re-pin guard in :func:`write_usage` then stops idle status-line writers from
    re-pinning the bad boundary between fetches. Never raises: a missing token, an
    expired token, an HTTP/timeout error, or malformed JSON all return ``None`` with no
    write, so callers degrade to the last cache. The endpoint rate-limits tightly
    (observed HTTP 429 with ``retry-after: 2`` when two accounts fetch back-to-back), so
    a 429 carrying a small ``Retry-After`` is retried ONCE after sleeping it off.

    A 429 carrying a *large* ``Retry-After`` (observed 3357 s) persists
    ``oauth_backoff_until = now + min(Retry-After, _OAUTH_BACKOFF_CAP_SEC)`` into the cache
    (preserving every other field) before returning ``None``, so :func:`claude_usage_stale`
    suppresses re-attempts machine-wide until the server-given time. A successful fetch
    writes a fresh payload WITHOUT that key, clearing the backoff.
    """
    now = int(time.time()) if now is None else now
    token = _keychain_oauth_token(account)
    if not token:
        return None
    raw, retry_after_sec = _get_oauth_usage_body(token)
    if raw is None:
        # A 429 with a large Retry-After: persist a backoff so claude_usage_stale reports
        # the cache fresh until the server-given time (capped), instead of the daemon + TUI
        # re-attempting a rate-limited endpoint every few minutes all day.
        if retry_after_sec > 0:
            _persist_oauth_backoff(account, now + min(retry_after_sec, _OAUTH_BACKOFF_CAP_SEC))
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    snap = _parse_oauth_usage(data, now)
    if snap is None:
        return None
    snap.oauth_fetched_at = now
    path = _usage_path(account)
    # Authoritative replace: a fresh payload with NO ``oauth_backoff_until`` key, which
    # clears any backoff a prior 429 recorded (the fetch just succeeded).
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _flock(path.with_name(path.name + ".lock")):
            windows = {"five_hour": snap.five_hour, "seven_day": snap.seven_day}
            payload = {
                "captured_at": now,
                "config_dir_hash": _account_hash(account),
                "five_hour": _window_dict(snap.five_hour),
                "seven_day": _window_dict(snap.seven_day),
                "full_since": _full_since(_read_validated(account), windows, now),
                "oauth_fetched_at": now,
            }
            _atomic_write_json(path, payload)
    except OSError:
        return None
    return snap


def claude_usage_stale(account: str, refresh_sec: float, now: int | None = None) -> bool:
    """True if *account* has never been OAuth-fetched or the fetch is older than *refresh_sec*.

    Keyed on ``oauth_fetched_at`` (NOT ``captured_at``): the status line bumps
    ``captured_at`` every few seconds, so keying on it would mask fetch staleness. The
    call sites choose *refresh_sec* via :func:`adaptive_interval` (idle vs active), exactly
    like the Copilot card.

    **429 backoff:** while ``now`` is before a persisted ``oauth_backoff_until`` (set by
    :func:`fetch_claude_usage` on a large-``Retry-After`` 429) this returns ``False`` —
    reporting the cache "fresh" — so the daemon and TUI, which both gate their fetch spawn
    on this one function, stop re-attempting a rate-limited endpoint until it passes.
    """
    now = int(time.time()) if now is None else now
    if now < oauth_backoff_until(account):
        return False
    fetched = oauth_fetched_at(account)
    if fetched <= 0:
        return True
    return (now - fetched) >= refresh_sec


# --- Subscription end dates (the " -> 30.9" a card's border title can carry) --------
#
# Neither vendor publishes a renewal date to the surfaces we can reach:
#
# * Anthropic's OAuth ``/profile`` carries ``subscription_created_at`` /
#   ``subscription_status`` / ``billing_type`` but NO ``current_period_end`` — so the
#   next charge is *derived* from the billing anniversary (:func:`next_anniversary`).
# * ChatGPT's ``backend-api/subscriptions`` answers 403 behind Cloudflare (only
#   ``wham/usage`` is reachable with the Codex token), leaving the id_token's
#   ``chatgpt_subscription_active_until`` claim — refreshed only by a ``codex login``,
#   so it goes stale within weeks and is offered as ``auto`` but never as the default.
#
# Hence ``subscription_ends`` takes a PINNED date per card as its normal mode, with
# ``auto`` as the opt-in derivation. Empty (the default) touches neither endpoint.
_OAUTH_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
# A billing anniversary moves once a month at most, so a day-old answer is as good as a
# fresh one — and this fetch rides along with the usage fetch, whose own throttle is
# minutes. Refetching it every 10 minutes would be pure waste on a rate-limited host.
_PROFILE_REFRESH_SEC = 86_400
# (path, mtime_ns) → the cached ``subscription_created_at``, so the 5 s render tick can
# ask for a card's date without re-reading (and re-parsing) the file every time. Same
# shape as _codex_email_cache.
_profile_cache: dict[tuple[str, int], str] = {}


def _profile_path(account: str) -> Path:
    """Per-account subscription-profile cache path.

    A file of its own rather than a field inside ``usage.json``: that cache has an
    authoritative-replace merge (see :func:`write_usage`) which a slow, unrelated,
    once-a-day fetch has no business participating in.
    """
    return config.app_home() / f"profile-{account}-{_account_hash(account)}.json"


def read_subscription_created_at(account: str = "private") -> str:
    """*account*'s cached ``subscription_created_at`` (ISO-8601), or ``""``. Never raises.

    Memoized on the cache file's ``(path, mtime_ns)`` — the TUI asks on every render
    tick, and the file changes at most once a day.
    """
    path = _profile_path(account)
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return ""
    if key not in _profile_cache:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        created = data.get("subscription_created_at") if isinstance(data, dict) else None
        _profile_cache[key] = created if isinstance(created, str) else ""
    return _profile_cache[key]


def profile_fetched_at(account: str = "private") -> int:
    """When *account*'s profile cache was last written (epoch seconds); ``0`` if never."""
    try:
        data = json.loads(_profile_path(account).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return _int_field(data, "fetched_at") if isinstance(data, dict) else 0


def claude_profile_stale(
    account: str, refresh_sec: float = _PROFILE_REFRESH_SEC, now: int | None = None
) -> bool:
    """True if *account*'s subscription profile has never been fetched, or is a day old."""
    now = int(time.time()) if now is None else now
    fetched = profile_fetched_at(account)
    if fetched <= 0:
        return True
    return (now - fetched) >= refresh_sec


def fetch_claude_profile(account: str = "private", now: int | None = None) -> str:
    """Fetch and cache *account*'s ``subscription_created_at``; return it (``""`` on failure).

    Best-effort and silent, exactly like :func:`fetch_claude_usage`: no Keychain token,
    a non-200, or unparseable JSON simply leaves the cache untouched and returns ``""``,
    so a card configured ``auto`` shows no date rather than a wrong one. Only ever called
    out-of-band (``ccc claude-usage``), never on a render path.
    """
    now = int(time.time()) if now is None else now
    token = _keychain_oauth_token(account)
    if not token:
        return ""
    # Imported here: urllib.request pulls http.client + email, which ccc ls never needs.
    from urllib.request import Request, urlopen  # pylint: disable=import-outside-toplevel

    req = Request(  # noqa: S310  # fixed https:// endpoint
        _OAUTH_PROFILE_URL,
        headers={"Authorization": f"Bearer {token}", "anthropic-beta": _OAUTH_BETA_HEADER},
    )
    try:
        with urlopen(req, timeout=15) as resp:  # noqa: S310  # fixed https://
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return ""
    org = data.get("organization") if isinstance(data, dict) else None
    created = org.get("subscription_created_at") if isinstance(org, dict) else None
    if not isinstance(created, str) or not created:
        return ""
    path = _profile_path(account)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(path, {"subscription_created_at": created, "fetched_at": now})
    except OSError:
        return ""
    return created


def next_anniversary(created: str, today: date | None = None) -> date | None:
    """The next monthly billing anniversary of an ISO-8601 *created* timestamp.

    ``subscription_created_at`` is the only date Anthropic's profile exposes, so the
    renewal day is inferred from it: the same day-of-month, at or after *today*. A day
    that a short month does not have is clamped to that month's last day (Stripe's own
    rule for a 31st subscription in February). Returns ``None`` for anything unparseable.

    Deliberately the MONTHLY anniversary even though the plan could be annual: it is the
    earlier of the two answers, and this date exists to be cancelled before.
    """
    text = created.strip().replace("Z", "+00:00")
    try:
        start = datetime.fromisoformat(text).date()
    except ValueError:
        return None
    today = datetime.now().date() if today is None else today
    year, month = today.year, today.month
    for _ in range(2):  # this month, else the next one — never more
        day = min(start.day, calendar.monthrange(year, month)[1])
        candidate = datetime(year, month, day).date()
        if candidate >= today:
            return candidate
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return None


def codex_subscription_until(home: Path | None) -> date | None:
    """*home*'s ChatGPT subscription end from its id_token, or ``None``. Never raises.

    The ``chatgpt_subscription_active_until`` claim inside ``auth.json``'s id_token —
    the ONLY subscription date reachable for a Codex login, and only as fresh as the
    last ``codex login`` (its sibling ``chatgpt_subscription_last_checked`` claim shows
    how stale). That is why ``auto`` is offered for a Codex card but a pinned date is
    the documented default.
    """
    if home is None:
        return None
    data = _codex_auth_data(home) or {}
    tokens = data.get("tokens")
    token = tokens.get("id_token") if isinstance(tokens, dict) else data.get("id_token")
    claims = _jwt_claims(token)
    auth = claims.get("https://api.openai.com/auth") if claims else None
    until = auth.get("chatgpt_subscription_active_until") if isinstance(auth, dict) else None
    if not isinstance(until, str) or not until:
        return None
    try:
        return datetime.fromisoformat(until.strip().replace("Z", "+00:00")).date()
    except ValueError:
        return None


def format_end_date(day: date, today: date) -> str:
    """A renewal date as a card-title suffix: ``30.9`` — or ``30.9!`` once it is past.

    Swiss ``D.M``, no zero padding and no year: four columns for the two facts that
    matter on a 32-cell title. The ``!`` is what stops a PINNED date from quietly
    rotting after its renewal — an ``auto`` date rolls forward on its own and never
    earns one.
    """
    text = f"{day.day}.{day.month}"
    return f"{text}!" if day < today else text


def subscription_suffix(
    card: str,
    ends: dict[str, str],
    home: Path | None = None,
    today: date | None = None,
) -> str:
    """The `` -> 30.9`` a card's border title carries, or ``""`` when it carries none.

    *ends* is :func:`config.parse_subscription_ends`'s map. A card missing from it (the
    default for all four) gets ``""`` and costs nothing. ``auto`` derives the date —
    :func:`next_anniversary` off the cached Claude profile for the two Claude cards,
    :func:`codex_subscription_until` off the id_token for the two Codex ones — and also
    yields ``""`` when that source has nothing to say, so an unreachable endpoint shows
    no date rather than a wrong one. *home* is the card's ``CODEX_HOME`` and is only
    read for a Codex card.
    """
    spec = ends.get(card, "")
    if not spec:
        return ""
    today = datetime.now().date() if today is None else today
    if spec != "auto":
        try:
            day: date | None = datetime.fromisoformat(spec).date()
        except ValueError:
            return ""
    elif card in config.SUBSCRIPTION_CARD_ACCOUNTS:
        day = next_anniversary(
            read_subscription_created_at(config.SUBSCRIPTION_CARD_ACCOUNTS[card]), today
        )
    else:
        day = codex_subscription_until(home)
    return f" -> {format_end_date(day, today)}" if day is not None else ""


def _force_exhausted_window(
    five: Window | None, seven: Window | None, now: int
) -> tuple[Window | None, Window | None]:
    """Pin the window that a live refusal proves is full to 100%.

    A refusal means an included window reached its limit — but the call that FILLS a
    window returns the windowless refusal instead of a fresh reading, so the last
    numbers on record are pre-limit (81% on 2026-08-28, never 100%). Left alone they
    read as comfortable headroom to every consumer: the card, ``ccc quota -p codex``,
    the offload gate, another agent's router. Reporting 100% is what stops something
    else from spending a turn discovering the block for itself.

    The full window is taken to be the **most-consumed live one**: it is the one that
    filled, and its ``resets_at`` is when access actually returns. Windows whose reset
    has already passed are not live and are never chosen.
    """
    live = [
        (name, window)
        for name, window in (("five_hour", five), ("seven_day", seven))
        if window is not None and window.resets_at > now
    ]
    if not live:
        return five, seven
    name, window = max(live, key=lambda item: item[1].used_percentage)
    full = Window(used_percentage=100.0, resets_at=window.resets_at)
    return (full if name == "five_hour" else five), (full if name == "seven_day" else seven)


# --- Live OpenAI Codex usage (the ChatGPT "Settings → Usage" numbers) ----------
#
# Codex DOES have a usage endpoint after all: the web app's own
# ``chatgpt.com/backend-api/wham/usage``, authorized by the ChatGPT OAuth token that
# ``codex login`` parks in ``$CODEX_HOME/auth.json``. That matters because the rollout
# files are only as fresh as the last Codex turn: on 2026-08-30 the newest windowed
# rollout event was ~14 h old and its 5h reset had already passed, so the only "live"
# window left to pin a refusal on was the WEEKLY one — the card read "Week: 100%,
# access returns in 6d 8h" while the web page said the 5h window was full (19 m to go)
# and the week still had 77% headroom. Live data attributes the block correctly.
#
# The fetch is opt-in (``codex_usage``), throttled (:func:`codex_usage_stale`) and run
# out-of-band — the daemon and a detached ``ccc codex-usage`` — never on the render path;
# :func:`read_codex_live` only reads the cached JSON. More than one CODEX_HOME can be
# configured (``codex_home_private``), so every path here is per-home and every cache
# file is named after a hash of its home.


def _codex_auth_data(home: Path) -> dict | None:
    """Parsed ``<home>/auth.json``, or ``None`` when absent/unreadable/not JSON."""
    return _load_json_dict(home.expanduser() / "auth.json")


def _codex_auth_tokens(home: Path) -> tuple[str, str] | None:
    """``(access_token, account_id)`` for *home*'s ChatGPT login, else ``None``.

    Requires ``auth_mode`` to be absent or ``"chatgpt"`` (an API-key login has no
    subscription windows to report) and both token fields to be non-empty strings. The
    token is never logged or printed.
    """
    data = _codex_auth_data(home)
    if data is None:
        return None
    mode = data.get("auth_mode")
    if mode is not None and mode != "chatgpt":
        return None
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return None
    access = tokens.get("access_token")
    account = tokens.get("account_id")
    if not isinstance(access, str) or not access:
        return None
    if not isinstance(account, str) or not account:
        return None
    return access, account


def _jwt_claims(token: object) -> dict | None:
    """A JWT's decoded payload segment — NO signature verification.

    We are reading our own already-trusted local credential purely to label a card, so
    verifying it would buy nothing (and would need OpenAI's JWKS). Any malformed input
    yields ``None``.
    """
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    try:
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        claims = json.loads(raw)
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    return claims if isinstance(claims, dict) else None


def _jwt_email(token: object) -> str | None:
    """The ``email`` claim of a JWT's payload segment, or ``None``."""
    claims = _jwt_claims(token)
    email = claims.get("email") if claims else None
    return email if isinstance(email, str) and email else None


def codex_account_email(home: Path) -> str | None:
    """Which ChatGPT account *home* is logged in as, or ``None``. Never raises.

    Read from ``<home>/auth.json``'s ``tokens.id_token`` JWT payload; when that carries
    no ``email`` claim, the last live snapshot's ``email`` (the endpoint returns it) is
    used instead. The JWT decode is memoized on the file's ``(path, mtime_ns)`` so the
    TUI can ask for it on every render tick.
    """
    path = home.expanduser() / "auth.json"
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    if key not in _codex_email_cache:
        data = _codex_auth_data(home) or {}
        tokens = data.get("tokens")
        _codex_email_cache[key] = _jwt_email(
            tokens.get("id_token") if isinstance(tokens, dict) else None
        ) or _jwt_email(data.get("id_token"))
    if _codex_email_cache[key]:
        return _codex_email_cache[key]
    # The fallback stays OUTSIDE the memo: a later fetch can supply the e-mail a
    # claim-less JWT never had, and auth.json's mtime would not change to invalidate it.
    cached = (_read_codex_live_data(home) or {}).get("email")
    return cached if isinstance(cached, str) and cached else None


def abbrev_email(email: str, *, squeeze_local: bool = False) -> str:
    """Shorten an address for a card title: ``first.last@example.org`` → ``first…@example.org``.

    A dotted local part keeps its first segment whole and drops the rest behind an
    ellipsis — the readable half of an address is its first word, and initials of the
    later segments (the old ``fi…la``) bought two columns at the cost of legibility.
    An undotted local part longer than five characters keeps its first two and last
    two; anything shorter is left alone. A string with no ``@`` is returned unchanged.

    **The domain is never touched.** It is half of what makes an address recognizable,
    and squeezing it produced titles (``first…@gm…om``) that no longer read as an
    address at all. When a title has to give up cells it gives up the LOCAL part
    instead: *squeeze_local* takes two characters per dotted segment
    (``first.last`` → ``fi.la``, ``openai.account`` → ``op.ac``), which is both
    shorter and more legible than a mangled domain. It is ignored when it would cost
    MORE than one extra cell over ``first…`` — a four-segment local part squeezes to
    far more, and there the card grows instead (see ``_set_card_expanded``). Within one
    cell the initials win: they keep every segment visible, which is what tells
    ``first.last.de@…`` apart from ``first.last@…`` on the card next to it, whereas
    ``first…`` collapses both to the same title.
    """
    local, sep, domain = email.partition("@")
    if not sep:
        return email
    if "." in local:
        short = f"{local.split('.')[0]}…"
        if squeeze_local:
            initials = ".".join(segment[:2] for segment in local.split("."))
            if len(initials) <= len(short) + 1:
                short = initials
    elif len(local) > 5:
        short = f"{local[:2]}…{local[-2:]}"
    else:
        short = local
    return f"{short}@{domain}"


# How many cells a card's border title may claim before the card grows past its CSS
# min-width. ``_set_card_expanded`` pins a collapsed card to ``len(title) + 6`` (the
# ``╭─ … ─╮`` furniture), and the #usage* min-width is 38 — so 32 cells of title keep
# every card exactly as wide as the narrowest one. Beyond that the whole right-hand
# column widens and the job-details pane pays for it, which is why a title that would
# overflow squeezes its domain instead. Keep in sync with _CARD_INNER_WIDTH / the CSS.
_CARD_TITLE_BUDGET = 32


# Marker a Codex card's title carries while its seat is somebody else's on a
# ``codex_seat_rota`` week: the seat is BLOCKED for every Codex consumer, and the card is
# collapsed to this one line, so the line has to say why. Two cells, and it is counted
# against _CARD_TITLE_BUDGET like everything else — an address that no longer fits
# squeezes its local part rather than widening the card.
CODEX_BLOCKED_MARK = "⛔"


def codex_card_title(home: Path | None, chord: str, suffix: str = "", *, mark: str = "") -> str:
    """Border title for a Codex card: ``t3:Codex first…@example.org``.

    *mark* is an optional state glyph placed between the chord and the product name
    (``t3:⛔Codex op.ac@example.org``) — today only :data:`CODEX_BLOCKED_MARK`, for a seat
    the weekly rota has handed to somebody else. It leads, like the chord, because a
    collapsed card is this line and nothing else.

    Naming the account is what keeps two Codex cards apart, so the vendor prefix gives
    way to the address: ``OpenAI Codex <account>`` overflowed the card's 34-column title
    on a long domain and Textual truncated the domain away — the one part that tells the
    accounts apart. When no e-mail can be resolved (no ``auth.json``, an API-key login,
    or ``home`` is ``None`` because the second home is not configured) the title degrades
    to plain ``<chord>:Codex``.

    *suffix* is the optional subscription-end marker (`` -> 30.9``, see
    :func:`subscription_suffix`). It costs eight cells, which is enough to push most
    addresses over :data:`_CARD_TITLE_BUDGET` — so an overflowing title squeezes its
    LOCAL part (``al.gl@gmail.com``) and keeps the domain whole; if that still does not
    fit, ``_set_card_expanded`` widens the card by the cells needed. The chord leads and
    the date is never truncated: they are the two things the title exists to say.

    An EMPTY *chord* drops the ``<chord>:`` prefix entirely rather than emitting a bare
    leading ``:`` — a ``codex_homes_extra`` card past the third one has no chord left to
    advertise, and a naked colon would read as a broken title.
    """
    prefix = f"{chord}:" if chord else ""
    prefix = f"{prefix}{mark}"
    email = codex_account_email(home) if home is not None else None
    if not email:
        return f"{prefix}Codex{suffix}"
    title = f"{prefix}Codex {abbrev_email(email)}{suffix}"
    if cell_len(title) <= _CARD_TITLE_BUDGET:
        return title
    return f"{prefix}Codex {abbrev_email(email, squeeze_local=True)}{suffix}"


def _codex_usage_path(home: Path) -> Path:
    """Per-``CODEX_HOME`` live-usage cache path (the home's path hashed into the name)."""
    digest = hashlib.sha1(  # noqa: S324  # cache-file naming, not security
        str(home.expanduser().resolve()).encode(), usedforsecurity=False
    ).hexdigest()[:8]
    return config.app_home() / f"codex_usage-{digest}.json"


def _wham_window(raw: object) -> tuple[int, Window] | None:
    """One endpoint window as ``(limit_window_seconds, Window)``; ``None`` if unusable."""
    if not isinstance(raw, dict):
        return None
    seconds = raw.get("limit_window_seconds")
    pct = raw.get("used_percent")
    resets = raw.get("reset_at")
    if seconds is None or pct is None or resets is None:
        return None
    try:
        return int(seconds), Window(used_percentage=float(pct), resets_at=int(resets))
    except (TypeError, ValueError):
        return None


def _wham_blocked_reason(data: dict) -> str:
    """Why Codex is refusing calls right now, or ``""`` when it is not.

    ``rate_limit_reached_type.type`` names the reason when there is one (mapped through
    :func:`codex_rollout.refusal_label`, so the wording matches the rollout-sourced
    refusal exactly). Failing that, an ``allowed: false`` / ``limit_reached: true`` rate
    limit is a plain window exhaustion.
    """
    reached = data.get("rate_limit_reached_type")
    kind = reached.get("type") if isinstance(reached, dict) else None
    if isinstance(kind, str) and kind.strip():
        return refusal_label(kind.strip())
    rate = data.get("rate_limit")
    if isinstance(rate, dict) and (
        rate.get("allowed") is False or rate.get("limit_reached") is True
    ):
        return "usage limit reached"
    return ""


def _parse_wham_usage(data: object, now: int) -> Usage | None:
    """Build a :class:`Usage` from a ``wham/usage`` response; ``None`` if unusable.

    Windows are picked by ``limit_window_seconds`` (18000 → the 5h session, 604800 → the
    week), NEVER by primary/secondary position. Returns ``None`` when neither window
    parses, so a garbage body can never overwrite a good cache. Pure — no network — so
    tests exercise it directly.
    """
    if not isinstance(data, dict):
        return None
    rate = data.get("rate_limit")
    windows: dict[int, Window] = {}
    if isinstance(rate, dict):
        for field_name in ("primary_window", "secondary_window"):
            parsed = _wham_window(rate.get(field_name))
            if parsed is not None:
                windows[parsed[0]] = parsed[1]
    five = windows.get(_WHAM_FIVE_HOUR_SEC)
    seven = windows.get(_WHAM_SEVEN_DAY_SEC)
    if five is None and seven is None:
        return None
    reason = _wham_blocked_reason(data)
    email = data.get("email")
    plan = data.get("plan_type")
    return Usage(
        captured_at=now,
        five_hour=five,
        seven_day=seven,
        blocked_reason=reason,
        blocked_at=now if reason else 0,
        live=True,
        email=email if isinstance(email, str) else "",
        plan_type=plan if isinstance(plan, str) else "",
    )


def _wham_other_windows(data: object) -> list[dict[str, Any]]:
    """Every parseable endpoint window that is NOT the 5h/7d pair, as cache dicts.

    A ``free`` plan reports ONE 30-day window (``limit_window_seconds: 2592000``) and no
    5h/7d at all (tp#2574 D5). That body is a real measurement, so its window is kept as
    ``{seconds, used_percent, resets_at}`` instead of being thrown away with the body.
    """
    if not isinstance(data, dict):
        return []
    rate = data.get("rate_limit")
    if not isinstance(rate, dict):
        return []
    others: list[dict[str, Any]] = []
    for field_name in ("primary_window", "secondary_window"):
        parsed = _wham_window(rate.get(field_name))
        if parsed is None or parsed[0] in (_WHAM_FIVE_HOUR_SEC, _WHAM_SEVEN_DAY_SEC):
            continue
        seconds, win = parsed
        others.append(
            {"seconds": seconds, "used_percent": win.used_percentage, "resets_at": win.resets_at}
        )
    return others


def _parse_wham_windowless(data: object, now: int) -> tuple[Usage, list[dict[str, Any]]] | None:
    """A 200 body with windows but no 5h/7d one: ``(windowless Usage, other windows)``.

    ``None`` when the body carries no parseable window at all, so a garbage body still
    writes nothing (the :func:`_parse_wham_usage` guard is unchanged).
    """
    others = _wham_other_windows(data)
    if not others or not isinstance(data, dict):
        return None
    reason = _wham_blocked_reason(data)
    email = data.get("email")
    plan = data.get("plan_type")
    snap = Usage(
        captured_at=now,
        five_hour=None,
        seven_day=None,
        blocked_reason=reason,
        blocked_at=now if reason else 0,
        live=True,
        email=email if isinstance(email, str) else "",
        plan_type=plan if isinstance(plan, str) else "",
    )
    return snap, others


# Why each home's newest live Codex fetch of THIS process gave no reading (see
# :func:`codex_fetch_failure`); a home whose last fetch succeeded, or never ran, is absent.
_CODEX_FETCH_FAILURES: dict[str, str] = {}
_WHAM_TIMED_OUT = -1  # the ``http_status`` of a call that ran out of time


def codex_fetch_failure(home: Path) -> str:
    """Why this process's last :func:`fetch_codex_usage` of *home* failed, or ``""``.

    In memory only: the one reader is the seat verdict, which runs its own refresh. A
    fetch still running (abandoned at the refresh deadline) reads as not finished.
    """
    return _CODEX_FETCH_FAILURES.get(str(home), "")


def _get_wham_usage_body(
    token: str, account_id: str, timeout: float = _WHAM_TIMEOUT_SEC
) -> tuple[str | None, int]:
    """GET the live usage endpoint as ``(body, http_status)``; never raises.

    ``status`` is the HTTP code on an HTTP error (401/403 = the token needs refreshing,
    which is what triggers the ``codex app-server`` fallback), ``200`` on success and
    ``0`` for a transport-level failure, :data:`_WHAM_TIMED_OUT` when the time ran out.

    *timeout* is capped by a caller fetching inside a budget (the runner's pre-selection
    refresh, plan D6 / debate O13): a best-effort measurement must never eat the run's
    own deadline.
    """
    # Imported here: urllib.request pulls http.client + email, which ccc ls never needs.
    from urllib.request import Request, urlopen  # pylint: disable=import-outside-toplevel

    req = Request(  # noqa: S310  # fixed https:// endpoint
        _WHAM_USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "ChatGPT-Account-Id": account_id,
            "Accept": "application/json",
            "User-Agent": "ccc",
        },
    )
    try:
        with urlopen(  # noqa: S310  # fixed https://
            req, timeout=max(1.0, float(timeout))
        ) as resp:
            return resp.read().decode("utf-8"), 200
    except urllib.error.HTTPError as err:
        return None, int(err.code)
    except (urllib.error.URLError, OSError, ValueError) as err:
        # A connect timeout arrives wrapped in URLError, a read timeout bare.
        timed_out = isinstance(getattr(err, "reason", err), TimeoutError)
        return None, _WHAM_TIMED_OUT if timed_out else 0


def _appserver_usage(limits: object, now: int) -> Usage | None:
    """Map an ``account/rateLimits/read`` result to a :class:`Usage`; ``None`` if unusable.

    Same duration-keyed rule as everywhere else, in the app-server's own spelling
    (``windowDurationMins`` 300 / 10080, ``usedPercent``, ``resetsAt``).
    """
    if not isinstance(limits, dict):
        return None
    windows: dict[int, Window] = {}
    for field_name in ("primary", "secondary"):
        raw = limits.get(field_name)
        if not isinstance(raw, dict):
            continue
        minutes = raw.get("windowDurationMins")
        pct = raw.get("usedPercent")
        resets = raw.get("resetsAt")
        if minutes is None or pct is None or resets is None:
            continue
        try:
            windows[int(minutes)] = Window(used_percentage=float(pct), resets_at=int(resets))
        except (TypeError, ValueError):
            continue
    five = windows.get(_FIVE_HOUR_MINUTES)
    seven = windows.get(_SEVEN_DAY_MINUTES)
    if five is None and seven is None:
        return None
    reached = limits.get("rateLimitReachedType")
    reason = refusal_label(reached.strip()) if isinstance(reached, str) and reached.strip() else ""
    plan = limits.get("planType")
    return Usage(
        captured_at=now,
        five_hour=five,
        seven_day=seven,
        blocked_reason=reason,
        blocked_at=now if reason else 0,
        live=True,
        plan_type=plan if isinstance(plan, str) else "",
    )


def _appserver_exchange(exe: str, frames: str, env: dict[str, str], timeout: float) -> str:
    """Run ``codex app-server``, feed it *frames*, return every stdout line it printed.

    stdin is held OPEN until the ``account/rateLimits/read`` reply (our request id) has
    arrived or *timeout* has elapsed: ``codex`` 0.153.4 shuts the server down on stdin
    EOF *before* answering a request that is still queued (observed 2026-09-10 — a
    ``subprocess.run(input=…)`` exchange got only the ``initialize`` reply back and the
    fallback silently returned nothing), so closing stdin right after writing is exactly
    what kills the answer. stdout is read as raw bytes under ``select`` so a text buffer
    can never hide a line that has already arrived. The child is terminated on the way
    out whatever happened; whatever it printed is returned for parsing.
    """
    collected = bytearray()
    try:
        proc = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with  # killed in finally
            [exe, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        )
    except (subprocess.SubprocessError, OSError, ValueError):
        return ""
    assert proc.stdin is not None and proc.stdout is not None  # noqa: S101  # Popen(PIPE)
    deadline = time.monotonic() + max(0.1, float(timeout))
    answer = f'"id":{_APPSERVER_LIMITS_ID}'.encode()
    try:
        try:
            proc.stdin.write(frames.encode("utf-8"))
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            return ""
        fd = proc.stdout.fileno()
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                break
            chunk = os.read(fd, 65536)
            if not chunk:
                break  # EOF: the server exited on its own
            collected.extend(chunk)
            # Stop as soon as the line carrying our reply is complete.
            if answer in collected and collected.rfind(b"\n") > collected.find(answer):
                break
    finally:
        with contextlib.suppress(OSError):
            proc.stdin.close()
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
    return collected.decode("utf-8", errors="replace")


def _fetch_codex_usage_appserver(home: Path, now: int | None = None) -> Usage | None:
    """Ask the official ``codex app-server`` for the rate limits; ``None`` on any failure.

    The fallback for a 401/403 from the HTTP endpoint: the access token in ``auth.json``
    has expired and only ``codex`` itself may refresh it (it writes the new one back).
    Three JSON-RPC frames go in on stdin (``initialize`` → ``initialized`` →
    ``account/rateLimits/read``); the answer arrives in ~2.5 s among unrelated
    notifications, so every stdout line without OUR request id is skipped. stdin stays
    open until that answer (or :data:`_APPSERVER_TIMEOUT_SEC`) — see
    :func:`_appserver_exchange` for why closing it early loses the reply.
    """
    exe = shutil.which("codex")
    if not exe:
        return None
    now = int(time.time()) if now is None else now
    frames = [
        {
            "jsonrpc": "2.0",
            "id": _APPSERVER_INIT_ID,
            "method": "initialize",
            "params": {"clientInfo": {"name": "ccc", "title": "ccc", "version": "0"}},
        },
        {"jsonrpc": "2.0", "method": "initialized"},
        {"jsonrpc": "2.0", "id": _APPSERVER_LIMITS_ID, "method": "account/rateLimits/read"},
    ]
    stdin = "".join(json.dumps(frame) + "\n" for frame in frames)
    env = dict(os.environ, CODEX_HOME=str(home.expanduser()))
    out = _appserver_exchange(exe, stdin, env, _APPSERVER_TIMEOUT_SEC)
    for line in out.splitlines():
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict) or obj.get("id") != _APPSERVER_LIMITS_ID:
            continue
        result = obj.get("result")
        return _appserver_usage(result.get("rateLimits") if isinstance(result, dict) else None, now)
    return None


def _write_codex_usage(
    home: Path, snap: Usage, now: int, other_windows: list[dict[str, Any]] | None = None
) -> None:
    """Persist *snap* as *home*'s live cache (atomic, under the same ``flock`` as the rest).

    ``captured_at`` dates the FIGURES, ``fetched_at`` the call — they coincide today but
    :func:`read_codex_usage` compares ``captured_at`` against the newest rollout event,
    so the two stay separate fields. *other_windows* (a windowless body's non-5h/7d
    windows, tp#2574 D5) is written only when non-empty, so a 5h/7d payload is unchanged.
    The whole file is rewritten, so a windowless write drops an older 5h/7d reading: it
    is no longer the seat's newest truth. The stored reading is first offered to the
    weekly unused ledger (:func:`_close_codex_week`). Never raises.
    """
    payload: dict[str, Any] = {
        "captured_at": snap.captured_at,
        "fetched_at": now,
        "home": str(home.expanduser().resolve()),
        "email": snap.email,
        "plan_type": snap.plan_type,
        "five_hour": _window_dict(snap.five_hour),
        "seven_day": _window_dict(snap.seven_day),
        "blocked_reason": snap.blocked_reason,
        "blocked_at": snap.blocked_at,
    }
    if other_windows:
        payload["other_windows"] = other_windows
    path = _codex_usage_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _flock(path.with_name(path.name + ".lock")):
            _close_codex_week(home, path, now)
            _atomic_write_json(path, payload)
    except OSError:
        pass


def _close_codex_week(home: Path, path: Path, now: int) -> None:
    """Close *home*'s stored week into the unused ledger before the cache is replaced.

    tp#2904 B5: the reading about to be overwritten may be the old week's last one, so
    :func:`codex_unused.close_week_if_due` sees it first. A payload written for another
    home is ignored. Never raises.
    """
    try:
        from . import codex_unused  # pylint: disable=import-outside-toplevel  # refresh path only

        stored = _load_json_dict(path)
        stored_home = stored.get("home") if stored else None
        if isinstance(stored_home, str) and stored_home != str(home.expanduser().resolve()):
            return
        codex_unused.close_week_if_due(home, stored, now)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass


def fetch_codex_usage(
    home: Path | None = None, now: int | None = None, *, timeout: float | None = None
) -> Usage | None:
    """Fetch *home*'s live Codex usage and cache it; ``None`` on any failure.

    Token from ``<home>/auth.json`` → HTTPS GET :data:`_WHAM_USAGE_URL` →
    :func:`_parse_wham_usage`. A 401/403 means the stored access token has expired, and
    only ``codex`` may refresh it, so that case falls back ONCE to
    :func:`_fetch_codex_usage_appserver` (which refreshes and writes the token back).
    Best-effort throughout: a missing/API-key ``auth.json``, an HTTP or timeout error, or
    a malformed body all return ``None`` with NO write, so callers keep the last cache.
    A body whose windows are all neither 5h nor 7d (a ``free`` plan's lone 30-day window,
    tp#2574 D5) is a measurement: it is cached with ``plan_type`` and ``other_windows``
    and returned as a windowless :class:`Usage` (see :func:`read_codex_live_meta`).

    *timeout* caps the HTTP call for a caller fetching inside a budget (plan D6, debate
    O13). When one is given and is smaller than the app-server fallback's own need
    (:data:`_APPSERVER_TIMEOUT_SEC`) that fallback is SKIPPED rather than started: a
    ~20 s subprocess launched under a 5 s budget cannot finish and only steals the
    caller's remaining time. A caller that passes NO timeout is not on a budget, so it
    keeps the fallback (this is the out-of-band refresh path, unchanged).

    The cause of a ``None`` is kept for :func:`codex_fetch_failure`.
    """
    home = config.codex_home() if home is None else home
    _CODEX_FETCH_FAILURES[str(home)] = "not finished in time"
    try:
        snap, failure = _fetch_codex_usage(home, now, timeout)
    except Exception as exc:
        _CODEX_FETCH_FAILURES[str(home)] = type(exc).__name__
        raise
    if snap is None:
        _CODEX_FETCH_FAILURES[str(home)] = failure
    else:
        _CODEX_FETCH_FAILURES.pop(str(home), None)
    return snap


def _fetch_codex_usage(
    home: Path, now: int | None, timeout: float | None
) -> tuple[Usage | None, str]:
    """:func:`fetch_codex_usage`'s work as ``(reading, why there is none)``."""
    now = int(time.time()) if now is None else now
    tokens = _codex_auth_tokens(home)
    if tokens is None:
        return None, "no ChatGPT login"
    budget = _WHAM_TIMEOUT_SEC if timeout is None else float(timeout)
    body, status = _get_wham_usage_body(*tokens, timeout=budget)
    snap: Usage | None = None
    if body is not None:
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            return None, "unreadable answer"
        snap = _parse_wham_usage(data, now)
        if snap is None:
            windowless = _parse_wham_windowless(data, now)
            if windowless is None:
                return None, "unreadable answer"
            _write_codex_usage(home, windowless[0], now, other_windows=windowless[1])
            return windowless[0], ""
    elif status in (401, 403) and (timeout is None or budget >= _APPSERVER_TIMEOUT_SEC):
        snap = _fetch_codex_usage_appserver(home, now)
    if snap is None:
        failure = {_WHAM_TIMED_OUT: "timed out", 0: "network error"}
        return None, failure.get(status, f"HTTP {status}")
    _write_codex_usage(home, snap, now)
    return snap, ""


def _read_codex_live_data(home: Path) -> dict | None:
    """*home*'s cached live snapshot as a dict, or ``None`` (absent / corrupt / foreign).

    The cache file is named after a hash of the home, and the payload ALSO records the
    home it was written for: a hash collision or a hand-copied file is refused rather
    than served under the wrong account.
    """
    data = _load_json_dict(_codex_usage_path(home))
    if data is None:
        return None
    stored_home = data.get("home")
    if isinstance(stored_home, str) and stored_home != str(home.expanduser().resolve()):
        return None
    return data


def read_codex_live(home: Path) -> Usage | None:
    """Load *home*'s last live snapshot, or ``None`` when absent/unreadable/windowless."""
    data = _read_codex_live_data(home)
    if data is None:
        return None
    try:
        five = _window(data.get("five_hour"))
        seven = _window(data.get("seven_day"))
        if five is None and seven is None:
            return None
        return Usage(
            captured_at=_int_field(data, "captured_at"),
            five_hour=five,
            seven_day=seven,
            blocked_reason=str(data.get("blocked_reason") or ""),
            blocked_at=_int_field(data, "blocked_at"),
            live=True,
            email=str(data.get("email") or ""),
            plan_type=str(data.get("plan_type") or ""),
        )
    except (TypeError, ValueError):
        return None


def read_codex_live_meta(home: Path) -> dict[str, Any] | None:
    """*home*'s WINDOWLESS live record ``{plan_type, captured_at, other_windows}``, else ``None``.

    Set only when the newest live fetch carried no 5h/7d window (tp#2574 D5, e.g. a
    ``free`` plan's lone 30-day window). :func:`read_codex_live` returns ``None`` for such
    a cache, so this is the only reader that sees the plan the seat is on now. A cache
    with a 5h/7d window, or none at all, gives ``None``.
    """
    data = _read_codex_live_data(home)
    if data is None:
        return None
    try:
        if _window(data.get("five_hour")) is not None or _window(data.get("seven_day")) is not None:
            return None
        raw = data.get("other_windows")
        others: list[dict[str, Any]] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            others.append(
                {
                    "seconds": int(item["seconds"]),
                    "used_percent": float(item["used_percent"]),
                    "resets_at": int(item["resets_at"]),
                }
            )
        if not others:
            return None
        return {
            "plan_type": str(data.get("plan_type") or ""),
            "captured_at": _int_field(data, "captured_at"),
            "other_windows": others,
        }
    except (KeyError, TypeError, ValueError):
        return None


def codex_usage_stale(home: Path, refresh_sec: float, now: int | None = None) -> bool:
    """True if *home*'s live cache is missing or older than *refresh_sec* (drives refresh).

    Mtime-based, like :func:`copilot_usage_stale`; the call sites pick *refresh_sec* with
    :func:`adaptive_interval` (``codex_usage_refresh_sec`` idle, the shorter
    ``codex_usage_refresh_active_sec`` while a job works).
    """
    now = int(time.time()) if now is None else now
    try:
        mtime = _codex_usage_path(home).stat().st_mtime
    except OSError:
        return True
    return (now - int(mtime)) >= refresh_sec


# Per-home directory listing of ``sessions/**``: ``{dir: (dir mtime_ns, subdirs, rollout files)}``.
# A directory's mtime moves only when an entry is created, removed or renamed in it, so an
# unchanged day directory reuses its listing instead of being re-read (the ~1900-file glob
# cost 60-90 ms on every TUI build). A rollout's OWN mtime moves on every append without
# touching its directory, so the files are still stat'ed on each call (that is the sort key).
_rollout_listing: dict[str, dict[str, tuple[int, list[str], list[str]]]] = {}


def _list_rollout_dir(
    path: str, cache: dict[str, tuple[int, list[str], list[str]]], seen: set[str]
) -> list[str]:
    """Rollout files under *path* (recursively), re-reading only directories whose mtime moved."""
    seen.add(path)
    mtime_ns = os.stat(path).st_mtime_ns
    entry = cache.get(path)
    if entry is None or entry[0] != mtime_ns:
        subdirs: list[str] = []
        files: list[str] = []
        with os.scandir(path) as it:
            for item in it:
                if item.is_dir(follow_symlinks=False):
                    subdirs.append(item.path)
                elif item.name.startswith("rollout-") and item.name.endswith(".jsonl"):
                    files.append(item.path)
        entry = (mtime_ns, subdirs, files)
        cache[path] = entry
    found = list(entry[2])
    for sub in entry[1]:
        try:
            found.extend(_list_rollout_dir(sub, cache, seen))
        except OSError:  # removed since its parent was listed; the parent's mtime moved too
            cache.pop(sub, None)
    return found


def _codex_rollout_files(home: Path) -> list[Path]:
    """*home*'s session rollout files, newest mtime first ( ``[]`` when there are none)."""
    return [Path(name) for name, _st in _codex_rollout_stats(home)]


def _codex_rollout_stats(home: Path) -> list[tuple[str, os.stat_result]]:
    """``(path, stat)`` of *home*'s rollout files, newest mtime first (one stat each)."""
    root = str(home / "sessions")
    cache = _rollout_listing.setdefault(root, {})
    seen: set[str] = set()
    try:
        names = _list_rollout_dir(root, cache, seen)
    except OSError:
        cache.clear()
        return []
    for stale in set(cache) - seen:  # directories that vanished since the last call
        del cache[stale]
    stamped: list[tuple[str, os.stat_result]] = []
    for name in names:
        try:
            stamped.append((name, os.stat(name)))
        except OSError:  # a rollout deleted between the listing and the stat
            continue
    stamped.sort(key=lambda item: item[1].st_mtime, reverse=True)
    return stamped


def _file_key(name: str, st: os.stat_result) -> _FileKey:
    """The aggregate-cache fingerprint of one file."""
    return (name, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _path_key(path: Path) -> _FileKey:
    """:func:`_file_key` of *path*; :data:`_NO_FILE` when it does not exist."""
    try:
        return _file_key(str(path), path.stat())
    except OSError:
        return _NO_FILE


def _codex_rollout_snapshot(files: list[Path], now: int) -> Usage | None:
    """The freshest windowed ``rate_limits`` event across *files*, as a :class:`Usage`.

    Picks the newest EVENT, not the first file in mtime order, and dates it by the
    event's own timestamp. File mtime is not a proxy for event age: Codex re-touches
    old rollout files (resumed threads, writer locks), and on 2026-08-29 a 3-day-old
    file sat at position 0 by mtime, so breaking on the first hit returned a 08-25
    reading of 19% while the real newest event said 81%. ``_codex_rate_snapshot`` in
    codex_in_claude.py already picks by ``max(captured_at)``; this mirrors it.

    Each file is answered by the per-process rollout evidence memo, so a re-merge after
    a live-cache rewrite reads no rollout bytes.
    """
    freshest = max(
        (ev.rate for ev in _rollout_scan(files[:_CODEX_SCAN_LIMIT]) if ev.rate is not None),
        key=lambda item: item.captured_at,
        default=None,
    )
    if freshest is None:
        return None
    windows = {
        minutes: Window(used_percentage=parsed.used_percent, resets_at=parsed.resets_at)
        for minutes, parsed in freshest.windows.items()
    }
    return Usage(
        captured_at=freshest.captured_at or now,
        five_hour=windows.get(_FIVE_HOUR_MINUTES),
        seven_day=windows.get(_SEVEN_DAY_MINUTES),
        malformed=freshest.malformed,
    )


def _staple_refusal(snapshot: Usage | None, refusal: object, now: int) -> Usage:
    """Re-issue *snapshot* with the live refusal stapled on and the full window at 100%.

    The windows keep reporting the last successful call's figures while Codex rejects
    everything, so without this the card shows comfortable headroom — see
    :func:`_force_exhausted_window`. Every other attribute (``live``/``email``/
    ``plan_type``) is carried over, so a stapled LIVE snapshot still renders as live.
    """
    reached_type = getattr(refusal, "reached_type", "")
    captured = getattr(refusal, "captured_at", now)
    five, seven = _force_exhausted_window(
        snapshot.five_hour if snapshot is not None else None,
        snapshot.seven_day if snapshot is not None else None,
        now,
    )
    return Usage(
        captured_at=snapshot.captured_at if snapshot is not None else captured,
        five_hour=five,
        seven_day=seven,
        blocked_reason=refusal_label(reached_type),
        blocked_at=captured,
        live=snapshot.live if snapshot is not None else False,
        email=snapshot.email if snapshot is not None else "",
        plan_type=snapshot.plan_type if snapshot is not None else "",
        malformed=snapshot.malformed if snapshot is not None else False,
    )


def read_codex_usage(now: int | None = None, home: Path | None = None) -> Usage | None:
    """Current Codex rate-limit snapshot for *home* — the LIVE figures when they are newer.

    Two sources, and the newer one wins:

    * the live ``wham/usage`` cache (:func:`read_codex_live`), refreshed out-of-band when
      ``codex_usage`` is on, and
    * the newest windowed ``rate_limits`` block Codex wrote onto a ``token_count`` event
      in ``<home>/sessions/**/rollout-*.jsonl`` — as old as the last Codex turn.

    A live refusal (:func:`codex_rollout.latest_refusal`) is read separately from the
    windowless blocks the window scan skips and stapled on, EXCEPT when the chosen live
    snapshot is already newer than it (the endpoint reports the block itself, and its
    windows are the ones that actually filled). The refusal is scanned from THIS home's
    own rollouts — reading the pin-effective home here used to staple a private seat's
    refusal onto the team seat's row whenever a pin was active.

    The merged result is cached per home on the fingerprint of every scanned rollout
    file plus the live cache's, so the 5 s TUI refresh stays cheap when idle and a change
    to ANY scanned file (not just the newest) invalidates it. A miss re-merges from the
    per-file rollout evidence memo, which re-reads only files whose fingerprint moved.
    """
    now = int(time.time()) if now is None else now
    home = config.codex_home() if home is None else home
    stats = _codex_rollout_stats(home)[:_CODEX_SCAN_LIMIT]
    files = [Path(name) for name, _st in stats]
    key = (*(_file_key(name, st) for name, st in stats), _path_key(_codex_usage_path(home)))
    cached = _codex_cache.get(str(home))
    if cached is not None and cached[0] == key:
        return cached[1]
    rollout = _codex_rollout_snapshot(files, now) if files else None
    # A refusal lives in the windowless blocks the window scan skips, so it is read
    # separately: the windows keep reporting the last healthy figures while Codex rejects
    # every call, and only this field says so.
    refusal = latest_refusal(files)
    live = read_codex_live(home)
    snapshot: Usage | None
    if live is not None and (rollout is None or live.captured_at >= rollout.captured_at):
        snapshot = live
        # The live payload carries the refusal itself; only a refusal NEWER than the
        # fetch can add anything the endpoint had not seen yet.
        if refusal is not None and not snapshot.blocked and refusal.captured_at > live.captured_at:
            snapshot = _staple_refusal(snapshot, refusal, now)
    else:
        snapshot = rollout
        if refusal is not None:
            snapshot = _staple_refusal(snapshot, refusal, now)
    _codex_cache[str(home)] = (key, snapshot)
    return snapshot


def format_reset(resets_at: int, now: int | None = None) -> str:
    """Relative reset time, minute precision: ``in 1h 4m`` / ``in 4d 13h 4m``."""
    now = int(time.time()) if now is None else now
    delta = resets_at - now
    if delta <= 0:
        return "now"
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"in {days}d {hours}h {minutes}m"
    if hours:
        return f"in {hours}h {minutes}m"
    return f"in {minutes}m"


def _format_age(seconds: int) -> str:
    """Compact elapsed duration (minute precision): ``6h 25m`` / ``2d 3h`` / ``45m``.

    Mirrors :func:`format_reset`'s day/hour/minute arithmetic but for an already-elapsed
    span and with no ``in`` prefix — used for ages and renewal spans in the CLI/quota text.
    """
    seconds = max(0, seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _fill_for_pct(pct: float) -> str:
    """Pick a Claude bar fill from its own usage: green ≤65%, orange ≤85%, else red.

    Thresholds are inclusive at their upper bound: ``pct <= 65`` → green, ``pct <= 85``
    → orange, otherwise red. *pct* may be a float and need not be pre-clamped.
    """
    if pct <= 65:
        return _FILL_GREEN
    if pct <= 85:
        return _FILL_ORANGE
    return _FILL_RED


# ── The same bar, for a plain terminal ───────────────────────────────────────
#
# The card bars above are Rich ``Text`` and only render inside the TUI. ``ccc quota``'s
# report is plain ``print()``, so it needs the bar as a STRING — but it must be the *same*
# bar: background-filled cells with the figure embossed over them, one palette, one track
# colour. Hence this renderer sits here, next to :func:`_bar`.
#
# It keeps a colourless fallback the cards have no need for. A report is piped, redirected
# and pasted far more often than a TUI is, and ``█████░░░░40%`` still reads as a bar with
# every escape stripped, where a row of background-coloured spaces collapses into blanks.
_BAR_FILL_GLYPH = "\u2588"  # █ used
_BAR_TRACK_GLYPH = "\u2591"  # ░ remaining
# Padding inside an embossed label — the cells the caller left EMPTY, as opposed to the
# real spaces between its words. Colourless bars need the distinction: padding falls back
# to the bar glyph (so the proportion still reads), a real space stays a space (so
# `weekly: resets 2d 18h` does not come out as `weekly:█resets█2d█18h`). Callers compose
# labels with :func:`cli._emboss`, which uses this; a plain string still works and is
# treated as all-real, which is what a bare percentage wants.
BAR_PAD = "\u0000"

# The report's fill scale, and it is NOT the cards' (:func:`_fill_for_pct`, green ≤65 /
# orange ≤85 / red). A card is an at-a-glance health light where "getting warm" earns a
# colour early; the report is the oracle's own table, and there a colour that disagrees
# with the verdict beside it is a bug — a seat at 97 % is `available`, so painting it the
# same red as an exhausted one says "stop" about a rung the very next column says to use.
# So the bar is painted in the oracle's vocabulary instead: green below the routing RISK
# threshold, orange while risky, red only once the window is actually FULL (quota's
# ``_RISKY_PCT`` / ``_EXHAUSTED_PCT`` — restated rather than imported, because ``quota``
# imports this module and not the other way round; a test pins them equal).
_CLI_RISKY_PCT = 90.0
_CLI_FULL_PCT = 100.0
# Wide enough for an embossed "100%" plus a readable stretch of bar on both sides.
_CLI_BAR_WIDTH = 13


def _hex_rgb(color: str) -> tuple[int, int, int]:
    """``"#3fb950"`` → ``(63, 185, 80)``. The card palette is hex; ANSI wants ints."""
    raw = color.lstrip("#")
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def cli_fill_for_pct(pct: float) -> str:
    """The report's fill: green until risky, orange while risky, red only when full."""
    if pct >= _CLI_FULL_PCT:
        return _FILL_RED
    if pct >= _CLI_RISKY_PCT:
        return _FILL_ORANGE
    return _FILL_GREEN


def ansi_bar(
    pct: float,
    *,
    width: int = _CLI_BAR_WIDTH,
    color: bool = True,
    label: str | None = None,
) -> str:
    """A *width*-cell usage bar with its percentage embossed, for a plain terminal.

    *pct* is the percentage USED (the cards' convention) and is clamped to 0–100. The
    figure rides INSIDE the bar, right-aligned, exactly as the cards emboss their reset
    time — that is what buys the report its two bar columns without a separate number
    column after each one. Pass *label* to emboss something else (``""`` for a bare bar).

    Colour mode paints every cell's background (fill or track) and the embossed glyphs
    on top — dark over the bright fill, light over the dark track. Colourless mode falls
    back to ``█``/``░`` runs with the label overwriting its cells, so a piped report still
    shows both the proportion and the number.

    Returns just the bar: it is exactly *width* terminal columns wide, but the escapes
    make ``len()`` useless, so the caller pads by the known width, never by measuring.
    """
    pct = max(0.0, min(100.0, pct))
    filled = round(pct / 100 * width)
    text = f"{pct:.0f}%" if label is None else label
    text = text[:width]
    start = width - len(text)  # right-aligned: the digits line up down the column
    if not color:
        # A label SPACE falls back to the bar glyph (the cards' trick): without colour the
        # glyphs are all a reader has to go on, so a full-width label would otherwise erase
        # the bar and leave a percentage floating in whitespace.
        cells = [_BAR_FILL_GLYPH if i < filled else _BAR_TRACK_GLYPH for i in range(width)]
        for offset, glyph in enumerate(text):
            if glyph != BAR_PAD:
                cells[start + offset] = glyph
        return "".join(cells)
    fill_rgb = _hex_rgb(cli_fill_for_pct(pct))
    track_rgb = _hex_rgb(_TRACK_COLOR)
    overlay = _hex_rgb(_OVERLAY_ON_FILL)
    on_track = _hex_rgb(_PCT_STYLE)
    out: list[str] = []
    current = ""  # last SGR emitted — a bar is at most four runs, not `width` of them
    for i in range(width):
        br, bg, bb = fill_rgb if i < filled else track_rgb
        glyph = text[i - start] if i >= start else BAR_PAD
        if glyph == BAR_PAD:
            sgr, glyph = f"\033[48;2;{br};{bg};{bb}m", " "
        else:
            fr, fg, fb = overlay if i < filled else on_track
            sgr = f"\033[1;38;2;{fr};{fg};{fb};48;2;{br};{bg};{bb}m"
        if sgr != current:
            out.append(sgr)
            current = sgr
        out.append(glyph)
    return "".join(out) + "\033[0m"


def _bar(
    pct: float,
    fill_color: str = _FILL_COLOR,
    *,
    label: str = "",
    label_color: str = _RESET_STYLE,
    width: int = _BAR_WIDTH,
) -> Text:
    """A *width*-cell usage bar with *label* embossed over it.

    The fill/track colours stay as each cell's background (usage stays visible);
    only the glyphs covered by *label* change — dark over the bright fill, the
    card's *label_color* over the dark track — so the reset text rides inside the
    bar instead of lengthening the row. *label* is left-aligned; its spaces fall
    back to a solid block so the bar reads as continuous.
    """
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    pct = max(0.0, min(100.0, pct))
    filled = round(pct / 100 * width)
    label = label[:width]
    cells = Text()
    for i in range(width):
        on_fill = i < filled
        cell_bg = fill_color if on_fill else _TRACK_COLOR
        glyph = label[i] if i < len(label) else " "
        # Every cell is a background-filled cell (so the fill/track colour shows as
        # usage); a label glyph rides on top in a contrasting colour. A space stays a
        # real space (kept in .plain) — visually identical to the rest of the bar.
        if glyph == " ":
            cells.append(" ", style=f"on {cell_bg}")
        else:
            fg = _OVERLAY_ON_FILL if on_fill else label_color
            cells.append(glyph, style=f"bold {fg} on {cell_bg}")
    return cells


def _bar_row(
    pct: float,
    fill_color: str = _FILL_COLOR,
    *,
    label: str = "",
    label_color: str = _RESET_STYLE,
) -> Text:
    """One full-width card row: the bar, then its percentage right after it.

    The row always spans ``_CARD_INNER_WIDTH``, so the percentage sits flush at the
    box's inner edge; the bar absorbs whatever the percentage does not need. The bar
    is therefore one cell narrower for a three-digit ``100%`` than for ``27%`` —
    that is what keeps the gap between bar and number at zero on every row.
    """
    pct_str = f"{int(round(pct))}%"
    row = _bar(
        pct,
        fill_color,
        label=label,
        label_color=label_color,
        width=max(1, _CARD_INNER_WIDTH - len(pct_str)),
    )
    row.append(pct_str + "\n", style=_PCT_STYLE)
    return row


def _window_idle(win: Window | None, captured_at: int, window_sec: int) -> bool:
    """True when *win* has not opened yet: 0% used and its reset a full window away.

    The shared predicate :func:`codex_rollout._window_idle_at` (slack
    :data:`codex_rollout._IDLE_WINDOW_SLACK_SEC`), measured from the snapshot's OWN
    capture time (not the render clock), so the verdict is stable across the TUI's
    refreshes.
    """
    return win is not None and _window_idle_at(
        win.used_percentage, win.resets_at, captured_at, window_sec
    )


def _idle_labels(rota: dict[str, Any] | None) -> tuple[str, str]:
    """The ``(session, week)`` emboss for a Codex window that has not opened yet.

    An idle window has no reset of its own, so on a seat with no rota the labels just
    say it is free. On a rota seat the useful dates are the rota's: while it is our week,
    the last day we hold the seat and the Monday it is ours again after the other
    holder's week; while it is not (a card expanded by hand), whose it is and the Monday
    it comes back. Both dates are rendered in the rota's own zone, like its week labels.
    """
    default = ("Session: free now", "Week: free · opens on first use")
    if not rota or not rota.get("holder"):
        return default
    zone = str(rota.get("tz") or "")
    next_mine_at = int(rota.get("next_mine_at") or 0)
    next_mine = str(rota.get("next_mine_label") or "")
    if rota.get("mine"):
        last_day = seat_rota.day_label(int(rota.get("next_other_at") or 0) - 1, zone)
        if not last_day or not next_mine:
            return default
        return f"Session: free through Sun {last_day}", f"Week: yours again {next_mine}"
    last_day = seat_rota.day_label(next_mine_at - 1, zone) if next_mine_at else ""
    if not last_day or not next_mine:
        return default
    session = f"Session: {rota['holder']} till Sun {last_day}"
    if cell_len(session) > _CARD_INNER_WIDTH - len("0%"):
        session = f"Session: {rota['holder']} till {last_day}"
    return session, f"Week: yours from {next_mine}"


def _section(  # pylint: disable=too-many-arguments
    prefix: str,
    win: Window | None,
    now: int,
    fill_color: str = _FILL_COLOR,
    label_color: str = _RESET_STYLE,
    *,
    label: str | None = None,
    stale: bool = False,
) -> Text:
    """One window as a single bar row: ``<prefix>Resets …`` embossed, percentage right.

    *prefix* names the window inside the bar (``"Session: "`` / ``"Week: "``) — the
    standalone title line above the bar was dropped so each window is just one row. Pass
    *label* to override the default ``<prefix>Resets …`` emboss (used for the idle-window
    labels), keeping the same bar/percentage rendering. *stale* (see
    :data:`_SESSION_STALE_AFTER_SEC` / :data:`_WEEK_STALE_AFTER_SEC`) drops the bar
    entirely in favour of a bare ``<prefix>?%`` — a coloured fill would otherwise imply
    a live reading the snapshot is too old to support.
    """
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    text = Text()
    if win is None:
        text.append(f"{prefix}—\n", style="grey50")
        return text
    if stale:
        text.append(f"{prefix}?%\n", style="grey50")
        return text
    # Reset time is embossed onto the bar (not appended after it) so the row stays
    # short — one line per window, and the card no longer grows wider than the bar.
    embossed = label if label is not None else f"{prefix}Resets {format_reset(win.resets_at, now)}"
    text.append_text(
        _bar_row(win.used_percentage, fill_color, label=embossed, label_color=label_color)
    )
    return text


def _render_card(  # pylint: disable=too-many-arguments
    usage: Usage,
    now: int,
    *,
    fill_color: str,
    label_color: str,
    fill_for_pct: Callable[[float], str] | None = None,
    staleness: tuple[int, int] | None = None,
    idle_window_sec: tuple[int, int] | None = None,
    rota: dict[str, Any] | None = None,
    absent_session: str = "",
) -> Text:
    """The two-bar card body (session + week), shared by both providers.

    When *fill_for_pct* is given, each bar's fill is chosen from *its own* usage
    percentage (:func:`_fill_for_pct` for the Claude cards' green/orange/red thresholds);
    when None the single flat *fill_color* is used for every bar (Codex/Copilot behaviour,
    exactly as before).

    *staleness*, when given, is ``(session_stale_after_sec, week_stale_after_sec)``:
    each row drops its bar for a bare ``?%`` once ``now - usage.captured_at`` exceeds
    its own threshold (see :func:`_section`). ``None`` (Codex/Copilot) keeps today's
    behaviour — a bar is always drawn from whatever figure the cache holds.

    *idle_window_sec*, when given, is ``(session_window_sec, week_window_sec)``: a row
    whose window has not opened yet (0% used, reset a full window length past
    ``usage.captured_at`` — see :func:`_window_idle`) is embossed with
    :func:`_idle_labels` over its 0% bar instead of the drifting ``Resets in …``
    placeholder the Codex endpoint reports for it (tp#226). ``None`` (the Claude cards)
    keeps the reset label on every row. *rota* is the seat's ``codex_seat_rota`` payload
    (:func:`quota.rota_verdict`), which turns those idle labels into dates.

    *absent_session*, when non-empty, replaces the bare ``Session: —`` row of a FRESH
    snapshot that carries no 5-hour window (``Session: <absent_session>``, grey, no bar):
    the source reported none, which is a reading, not a gap (tp#1475). A stale snapshot
    keeps the dash — there the window is unknown, not absent.
    """
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    def _fill(win: Window | None) -> str:
        if fill_for_pct is not None and win is not None:
            return fill_for_pct(win.used_percentage)
        return fill_color

    age = now - usage.captured_at
    session_stale = staleness is not None and age > staleness[0]
    week_stale = staleness is not None and age > staleness[1]
    session_label: str | None = None
    week_label: str | None = None
    if idle_window_sec is not None:
        idle_session, idle_week = _idle_labels(rota)
        if _window_idle(usage.five_hour, usage.captured_at, idle_window_sec[0]):
            session_label = idle_session
        if _window_idle(usage.seven_day, usage.captured_at, idle_window_sec[1]):
            week_label = idle_week

    # A full week makes the session window moot — nothing can be spent until the week
    # resets — so its row is dropped and the week bar turns red; the two-row card comes
    # back by itself once a fresh reading shows allowance again.
    week_full = (
        not week_stale and usage.seven_day is not None and usage.seven_day.used_percentage >= 100
    )
    text = Text()
    if not week_full and usage.five_hour is None and not session_stale and absent_session:
        text.append(f"Session: {absent_session}\n", style="grey50")
    elif not week_full:
        text.append_text(
            _section(
                "Session: ",
                usage.five_hour,
                now,
                _fill(usage.five_hour),
                label_color,
                label=session_label,
                stale=session_stale,
            )
        )
    # No blank line between the windows — keeps the card tight.
    text.append_text(
        _section(
            "Week: ",
            usage.seven_day,
            now,
            _FILL_RED if week_full else _fill(usage.seven_day),
            label_color,
            label=week_label,
            stale=week_stale,
        )
    )
    text.rstrip()
    return text


def render_usage(
    usage: Usage | None, now: int | None = None, *, accent: str = _CLAUDE_ACCENT
) -> Text:
    """Render the two-bar Claude ``/usage`` card as Rich ``Text`` for a ``Static``.

    *accent* colours the embossed reset labels so the two Claude cards read apart —
    private gold (:data:`_CLAUDE_ACCENT`), work blue (:data:`_CLAUDE_WORK_ACCENT`).
    Both colour each bar from its own usage via :func:`_fill_for_pct`
    (green ≤65% / orange ≤85% / red otherwise): same product, per-bar health colour.

    Session/Week each go stale (bare ``?%``, no bar) once the snapshot predates its own
    window's lifetime — see :data:`_SESSION_STALE_AFTER_SEC` / :data:`_WEEK_STALE_AFTER_SEC`.

    A fresh snapshot without a 5-hour window reads ``Session: no 5h limit reported``
    (:data:`CLAUDE_NO_SESSION_LABEL`), never a bare dash: Anthropic's ``/usage`` endpoint
    answers ``five_hour: null`` (and lists no ``session`` entry in ``limits[]``) for an
    account it currently meters by the week alone, and the status-line ``rate_limits``
    then carries no ``five_hour`` either (tp#1475).
    """
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    now = int(time.time()) if now is None else now
    if usage is None or usage.is_empty():
        return Text("—\n(start a turn to populate)", style="grey50")
    return _render_card(
        usage,
        now,
        fill_color=_FILL_COLOR,
        label_color=accent,
        fill_for_pct=_fill_for_pct,
        staleness=(_SESSION_STALE_AFTER_SEC, _WEEK_STALE_AFTER_SEC),
        absent_session=CLAUDE_NO_SESSION_LABEL,
    )


def _api_money(usd: float) -> str:
    """Card-sized dollars: whole dollars from $100 up, cents below."""
    return f"${usd:,.0f}" if abs(usd) >= 100 else f"${usd:,.2f}"


# The card's promo-credit row label when the grant configures none (``label:``).
API_PROMO_LABEL = "API PROMO"
API_CAP_LABEL = "API cap"
API_CLOUD_LABEL = "CLOUD"


def render_api_credit_row(status: dict[str, Any] | None, *, accent: str = _CLAUDE_ACCENT) -> Text:
    """The card rows for an account's API credits (``api_credits``).

    The promo-credit row: with a MEASURED balance (a fresh ``balance_json`` reading) a bar
    of the share of the grant used, embossed ``API PROMO: $X left →D.M.`` — no ``≈``: the
    figure and the date are the Console's own. With a spend estimate the same bar reads
    ``API PROMO: ≈$X left →D.M.``, and when a balance file is configured but not usable a
    grey line under it says why (``Console reading 7h old``). Without either it is a grey
    text line, never an empty bar: ``0%`` would claim an untouched grant. The leading
    words are the grant's ``label:`` (default :data:`API_PROMO_LABEL`).

    Right under it, when the account holds a one-time Claude Code cloud-session credit
    (a fresh, unexpired ``cloud_credit`` reading), a second bar of its share used,
    embossed ``CLOUD: $X left →D.M.`` (:func:`_api_cloud_row`); none without the credit.

    Under those, when the fresh reading carries the org's monthly spend cap AND that cap
    binds first (``cap_binds``: limit − spent < promo left + purchased), a second bar —
    spent ÷ limit — embossed ``API cap: $S of $L →D.M.`` (when it resets). That cap is
    a usage ceiling, not money, so it never reads as a balance. ``None`` (no grant
    configured for the account) renders nothing. *accent* colours the embossed labels
    like the card's reset labels (gold private, blue work).
    """
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    if not status:
        return Text()
    return (
        _api_promo_row(status, accent)
        + _api_cloud_row(status, accent)
        + _api_cap_row(status, accent)
    )


def _api_cloud_row(status: dict[str, Any], accent: str) -> Text:
    """:func:`render_api_credit_row`'s cloud-session credit row; empty without one."""
    import datetime as _dt  # pylint: disable=import-outside-toplevel

    from rich.text import Text  # pylint: disable=import-outside-toplevel

    pct = status.get("cloud_used_pct")
    if pct is None or not status.get("cloud_expires_on"):
        return Text()
    end = _dt.date.fromisoformat(str(status["cloud_expires_on"]))
    left = float(status.get("cloud_left_usd") or 0.0)
    label = f"{API_CLOUD_LABEL}: {_api_money(left)} left →{end.day}.{end.month}."
    return _bar_row(float(pct), _fill_for_pct(float(pct)), label=label, label_color=accent)


def _api_promo_row(status: dict[str, Any], accent: str) -> Text:
    """:func:`render_api_credit_row`'s promo-credit row (plus its grey note)."""
    import datetime as _dt  # pylint: disable=import-outside-toplevel

    from rich.text import Text  # pylint: disable=import-outside-toplevel

    prefix = str(status.get("label") or API_PROMO_LABEL)
    unusable = _api_unusable_row(status, prefix)
    if unusable is not None:
        return unusable
    failure = _api_failure_line(status)
    note = (
        Text(f"{status['balance_note']}\n", style="grey50")
        if status.get("balance_note")
        else Text()
    )
    expires = status.get("expires_on")
    if not expires:
        first = _dt.date.fromisoformat(str(status["next_grant_on"]))
        first_line = Text(f"{prefix}: first grant {first.day}.{first.month}.\n", style="grey50")
        return first_line + note + failure
    end = _dt.date.fromisoformat(str(expires))
    measured_pct = status.get("balance_used_pct")
    if status.get("balance_source") == "measured" and measured_pct is not None:
        left = float(status.get("balance_usd") or 0.0)
        label = f"{prefix}: {_api_money(left)} left →{end.day}.{end.month}."
        pct = float(measured_pct)
        return _bar_row(pct, _fill_for_pct(pct), label=label, label_color=accent) + failure
    est_pct = status.get("est_used_pct")
    if est_pct is None:
        why = "spend fetch failed" if status.get("spend_error") else "balance n/a"
        usd = float(status["usd_per_cycle"])
        line = Text(
            f"{prefix}: {_api_money(usd)} →{end.day}.{end.month}. · {why}\n", style="grey50"
        )
        return line + note + failure
    left = float(status.get("est_left_usd") or 0.0)
    label = f"{prefix}: ≈{_api_money(left)} left →{end.day}.{end.month}."
    pct = float(est_pct)
    # _bar_row ends its row with a newline, so the note lands on the line below.
    return _bar_row(pct, _fill_for_pct(pct), label=label, label_color=accent) + note + failure


def _card_clip(text: str) -> str:
    """*text* cut to :data:`_CARD_INNER_WIDTH` cells, ending in ``…`` when it was cut."""
    if cell_len(text) <= _CARD_INNER_WIDTH:
        return text
    while text and cell_len(text) > _CARD_INNER_WIDTH - 1:
        text = text[:-1]
    return text.rstrip() + "…"


def _reading_age(seconds: int) -> str:
    """``45s`` / ``12m`` / ``3h`` / ``2d`` — the age of a Console reading."""
    seconds = max(0, seconds)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


_API_UNUSABLE_WORDS = {
    "logged_out": "logged out",
    "read_failed": "read failed",
    "stale": "stale",
    "missing": "no Console reading",
}


def _api_unusable_row(status: dict[str, Any], prefix: str) -> Text | None:
    """The promo row of a balance file whose reading cannot be trusted, else ``None``.

    No bar, no figure, no percentage (the estimate would pass for the real balance): one
    warning line ``<label>: <state> · <age> old`` (no good reading ever: ``· no data``,
    short enough that ``API PROMO: wrong account · no data`` fits the card unclipped)
    plus the writer's own hint in grey.
    """
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    state = str(status.get("balance_state") or "")
    word = _API_UNUSABLE_WORDS.get(state)
    if word is None:
        return None
    if state == "logged_out" and status.get("balance_status") == "wrong_account":
        word = "wrong account"
    line = f"{prefix}: {word}"
    if state != "missing":
        age = status.get("balance_age_sec")
        line += f" · {_reading_age(int(age))} old" if age is not None else " · no data"
    out = Text(_card_clip(line) + "\n", style="bold yellow")
    hint = str(status.get("balance_hint") or "").strip()
    if hint:
        out += Text(_card_clip(hint) + "\n", style="grey50")
    return out


def _api_failure_line(status: dict[str, Any]) -> Text:
    """Grey line under a measured / no-promo row whose latest Console read failed."""
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    state = status.get("balance_state")
    failed = str(status.get("balance_status") or "ok")
    if failed == "ok" or state not in ("measured_failing", "no_promo"):
        return Text()
    line = f"Console {failed}"
    age = status.get("balance_age_sec")
    if state == "measured_failing" and age is not None:
        line += f" · figure {_reading_age(int(age))} old"
    return Text(_card_clip(line) + "\n", style="grey50")


def _api_cap_row(status: dict[str, Any], accent: str) -> Text:
    """:func:`render_api_credit_row`'s spend-cap row; empty without a fresh cap reading."""
    import datetime as _dt  # pylint: disable=import-outside-toplevel

    from rich.text import Text  # pylint: disable=import-outside-toplevel

    pct = status.get("cap_used_pct")
    if not status.get("cap_binds") or pct is None or status.get("cap_limit_usd") is None:
        return Text()
    spent, limit = float(status.get("cap_spent_usd") or 0.0), float(status["cap_limit_usd"])
    label = f"{API_CAP_LABEL}: {_api_money(spent)} of {_api_money(limit)}"
    if status.get("cap_resets_on"):
        resets = _dt.date.fromisoformat(str(status["cap_resets_on"]))
        label += f" →{resets.day}.{resets.month}."
    return _bar_row(float(pct), _fill_for_pct(float(pct)), label=label, label_color=accent)


def render_work_usage(usage: Usage | None, now: int | None = None) -> Text:
    """Render the *work* Claude ``/usage`` card (blue accent) — same product, blue reset."""
    return render_usage(usage, now, accent=_CLAUDE_WORK_ACCENT)


def render_codex_usage(
    usage: Usage | None, now: int | None = None, *, rota: dict[str, Any] | None = None
) -> Text:
    """Render the two-bar OpenAI Codex usage card (green bars) as Rich ``Text``.

    A refusal normally prefixes the bars with a red banner — but a snapshot whose
    exhausted window is already pinned at 100% needs none: that row reads
    ``Session: Resets in 19m … 100%``, which is both the refusal and when it lifts, so
    the banner only repeated it (``⛔ usage limit reached`` / ``access returns in 19m``)
    at the cost of two of the card's lines. A live pinned snapshot draws the bare bars; a
    rollout-sourced one keeps just the grey ``100% = the limit that fired; other figures
    are <age> old`` caveat, because there the 100% is ccc's pin and the other bar is the
    last SUCCESSFUL call's reading. The red banner stays only where the bars do NOT carry
    the block: no window data at all, or no live exhausted window to pin (see
    :func:`codex_exhausted_window`).

    A window that has not opened yet (0% used, reset a full window length past the
    capture — the endpoint's placeholder, see
    :data:`codex_rollout._IDLE_WINDOW_SLACK_SEC`) is embossed by :func:`_idle_labels`
    (free now; on a *rota* seat, until when and from when again) instead of a
    ``Resets in …`` that would creep forward on every refresh.
    """
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    now = int(time.time()) if now is None else now
    if usage is not None and usage.blocked:
        pinned = not usage.is_empty() and codex_exhausted_window(usage, now) is not None
        age = _format_age(now - usage.captured_at) if usage.captured_at else "?"
        # Live figures need no caveat: the endpoint reported the block AND the windows in
        # one answer, so the bars below ARE the state that fired. A rollout-sourced
        # snapshot instead carries the last SUCCESSFUL call's numbers, with only the
        # window ccc pinned reading 100% — say which is which.
        note = (
            f"live figures, {age} old"
            if usage.live
            else f"100% = the limit that fired; other figures are {age} old"
        )
        if pinned:
            # The 100% row already says "limit reached" and when it lifts; only the
            # rollout caveat has something to add.
            banner = Text() if usage.live else Text(note + "\n", style="grey50")
            return banner + _render_card(
                usage,
                now,
                fill_color=_CODEX_FILL,
                label_color=_CODEX_FILL,
                idle_window_sec=_CODEX_IDLE_WINDOW_SEC,
                rota=rota,
            )
        # The bars below are the last SUCCESSFUL call's figures and would read as healthy
        # headroom, so the refusal is stated first, in red, with the age of the numbers.
        # Card-sized wording (short_refusal_label), and no "BLOCKED —" prefix: the red ⛔
        # already says that, and the long CLI form wraps to three lines in 34 columns.
        banner = Text(f"⛔ {short_refusal_label(usage.blocked_reason)}\n", style="bold red")
        if usage.is_empty():
            return banner + Text("(no window data)", style="grey50")
        # The soonest window reset is when access actually returns — the refusal is a
        # rate limit, so waiting is the remedy. Say that, because the bars below still
        # show the last successful call's figures and read as headroom.
        resets = [
            w.resets_at for w in (usage.five_hour, usage.seven_day) if w and w.resets_at > now
        ]
        if resets:
            banner += Text(f"access returns {format_reset(min(resets), now)}\n", style="bold red")
        banner += Text(note + "\n", style="grey50")
        return banner + _render_card(
            usage,
            now,
            fill_color=_CODEX_FILL,
            label_color=_CODEX_FILL,
            idle_window_sec=_CODEX_IDLE_WINDOW_SEC,
            rota=rota,
        )
    if usage is None or usage.is_empty():
        return Text("—\n(run Codex to populate)", style="grey50")
    return _render_card(
        usage,
        now,
        fill_color=_CODEX_FILL,
        label_color=_CODEX_FILL,
        idle_window_sec=_CODEX_IDLE_WINDOW_SEC,
        rota=rota,
    )


# --- GitHub Copilot month-to-date usage ----------------------------------------
#
# Copilot bills against a **monthly** allowance (premium requests, resetting on the
# 1st) — historically premium requests, "AI Credits" since 2026-06. The card draws a
# bar of premium requests used ÷ the monthly quota (like the other two providers), with
# the AI-credit quantity and cost on a line beneath it. The data is the user's own, read
# via the official ``gh`` CLI hitting two per-user enhanced-billing endpoints
# (``/settings/billing/usage`` for AI credits, ``/settings/billing/premium_request/usage``
# for the bar) plus ``/copilot_internal/user`` for the seat's **live** credit meter and
# its real entitlement (:func:`_fetch_copilot_quota` — the only authoritative source for
# the denominator: entitlements differ per plan, and the billing endpoint lags by up to a
# day, so a hard-coded budget silently halves or doubles the percentage); no proxy. The
# network call is throttled (:func:`copilot_usage_stale`, cadence chosen by
# :func:`adaptive_interval` — the idle ``copilot_usage_refresh_sec`` normally, the shorter
# ``copilot_usage_refresh_active_sec`` while a job works) and run out-of-band (the daemon
# and a detached ``ccc copilot-usage`` spawn), never on the TUI's render path —
# :func:`read_copilot_usage` only reads the cached JSON.


@dataclass
class CopilotUsage:  # pylint: disable=too-many-instance-attributes  # one cache record
    """A month-to-date GitHub Copilot consumption snapshot (one billing month)."""

    captured_at: int  # Unix epoch seconds when ccc fetched it
    year: int
    month: int  # 1..12 (UTC, matching GitHub's billing month)
    sku: str  # GitHub SKU minus the "Copilot " prefix, e.g. "AI Credits"
    unit: str  # human unit for the figure, e.g. "AI credits" / "premium requests"
    quantity: float  # month-to-date count in ``unit``
    gross: float  # USD list price before the subscription discount
    net: float  # USD actually charged (0.0 ⇒ covered by the subscription)
    # Premium-request window (drives the bar): month-to-date premium requests used vs
    # the plan's monthly allowance, resetting on the 1st. Defaulted so older callers /
    # cached files without these fields still construct cleanly.
    premium_used: float = 0.0  # premium requests consumed this month
    premium_quota: int = 300  # monthly included premium requests
    premium_reset_at: int = 0  # Unix epoch of the next reset (1st of next month, UTC)
    # AI-Credit window (drives the bar once the seat is on usage-based billing, where
    # premium_used reads 0): credits used vs the seat's entitlement. Both are read from
    # the live per-seat quota endpoint (:func:`_fetch_copilot_quota`) when it answers;
    # ``credit_quota`` falls back to the configured ``copilot_credit_quota`` guess and
    # ``credits_used`` to the (up-to-a-day stale) billing ``quantity``.
    credit_quota: int = 1900  # AI-Credit budget the bar is drawn against (Business baseline)
    credits_used: float = 0.0  # live credits consumed this month (0.0 ⇒ use ``quantity``)
    quota_source: str = ""  # "api" (seat entitlement) or "config" (fallback guess)


def _copilot_usage_path() -> Path:
    return config.app_home() / "copilot_usage.json"


def _gh_exe() -> str | None:
    """Locate the ``gh`` CLI (PATH, then the usual Homebrew/system spots)."""
    found = shutil.which("gh")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh", "/usr/bin/gh"):
        if Path(cand).exists():
            return cand
    return None


def _clean_sku(sku: str) -> str:
    """``"Copilot AI Credits"`` → ``"AI Credits"`` (drop the redundant product prefix)."""
    return sku[len("Copilot ") :] if sku.startswith("Copilot ") else sku


def _clean_unit(unit_type: str) -> str:
    """Map GitHub's ``unitType`` to a compact, readable noun for the card."""
    return {"AICredits": "AI credits", "Requests": "premium requests"}.get(
        unit_type, (unit_type or "units").lower()
    )


def _summarize_copilot(items: list[dict], year: int, month: int, now: int) -> CopilotUsage:
    """Collapse a month's Copilot billing line-items into one headline figure.

    A month may carry more than one SKU (e.g. during the premium-request→AI-credit
    switch); units differ between SKUs, so the headline quantity is the **largest
    single SKU** by count, while the cost line sums gross/net across *all* Copilot
    rows (dollars are comparable even when units are not).
    """
    by_sku: dict[str, list[float]] = {}  # sku -> [qty, gross, net, unit_index]
    units: dict[str, str] = {}
    for item in items:
        sku = str(item.get("sku", ""))
        acc = by_sku.setdefault(sku, [0.0, 0.0, 0.0])
        acc[0] += float(item.get("quantity", 0) or 0)
        acc[1] += float(item.get("grossAmount", 0) or 0)
        acc[2] += float(item.get("netAmount", 0) or 0)
        units.setdefault(sku, str(item.get("unitType", "")))
    if not by_sku:
        return CopilotUsage(now, year, month, sku="", unit="", quantity=0.0, gross=0.0, net=0.0)
    head_sku, head = max(by_sku.items(), key=lambda kv: kv[1][0])
    return CopilotUsage(
        captured_at=now,
        year=year,
        month=month,
        sku=_clean_sku(head_sku),
        unit=_clean_unit(units.get(head_sku, "")),
        quantity=head[0],
        gross=sum(v[1] for v in by_sku.values()),
        net=sum(v[2] for v in by_sku.values()),
    )


def _write_copilot_usage(snap: CopilotUsage) -> None:
    payload = {
        "captured_at": snap.captured_at,
        "year": snap.year,
        "month": snap.month,
        "sku": snap.sku,
        "unit": snap.unit,
        "quantity": snap.quantity,
        "gross": snap.gross,
        "net": snap.net,
        "premium_used": snap.premium_used,
        "premium_quota": snap.premium_quota,
        "premium_reset_at": snap.premium_reset_at,
        "credit_quota": snap.credit_quota,
        "credits_used": snap.credits_used,
        "quota_source": snap.quota_source,
    }
    path = _copilot_usage_path()
    # Same flock + mkstemp treatment as write_usage (the daemon and a TUI-spawned
    # `ccc copilot-usage` can both write this cache): serialize and never raise.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _flock(path.with_name(path.name + ".lock")):
            _atomic_write_json(path, payload)
    except OSError:
        pass


def _next_month_reset(year: int, month: int) -> int:
    """Unix epoch (UTC) of the 1st of the month *after* ``year``/``month`` — the reset."""
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    return calendar.timegm((ny, nm, 1, 0, 0, 0, 0, 0, 0))


def _fetch_premium_used(gh: str, login: str) -> float:
    """Month-to-date premium requests (sum of ``grossQuantity``); 0.0 on any failure.

    Reads the per-user premium-request endpoint (the figure the bar is drawn against;
    GitHub's ``/users/{login}/settings/billing/usage`` API). Best-effort:
    since the 2026-06 switch to AI Credits this often reads 0, which is the true
    premium-request count, so the bar simply sits at 0% while credits accrue separately.
    """
    try:
        raw = subprocess.run(  # noqa: S603
            [gh, "api", f"/users/{login}/settings/billing/premium_request/usage"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return 0.0
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return 0.0
    if not isinstance(data, dict):
        return 0.0
    return sum(
        float(i.get("grossQuantity", 0) or 0)
        for i in data.get("usageItems", [])
        if isinstance(i, dict)
    )


def _fetch_copilot_internal(gh: str) -> dict | None:
    """The raw ``/copilot_internal/user`` payload (needs no extra token scope); None on failure."""
    try:
        raw = subprocess.run(  # noqa: S603
            [gh, "api", "/copilot_internal/user"],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        ).stdout
        data = json.loads(raw)
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _quota_from_internal(data: dict | None) -> tuple[int, float] | None:
    """``(entitlement, credits_used)`` from a ``/copilot_internal/user`` payload, or None.

    ``quota_snapshots.premium_interactions`` carries the seat's **actual** monthly
    entitlement and the credits burnt against it right now. When ``credits_used`` is
    absent it is derived from ``entitlement - remaining`` (older payload shape). None for
    an ``unlimited`` seat, a missing entitlement or malformed figures.
    """
    if not isinstance(data, dict):
        return None
    snap = (data.get("quota_snapshots") or {}).get("premium_interactions")
    if not isinstance(snap, dict) or snap.get("unlimited"):
        return None
    try:
        entitlement = int(float(snap.get("entitlement", 0) or 0))
        if snap.get("credits_used") is not None:
            used = float(snap.get("credits_used") or 0)
        else:
            used = max(0.0, entitlement - float(snap.get("remaining", entitlement) or 0))
    except (TypeError, ValueError):
        return None
    return (entitlement, used) if entitlement > 0 else None


def _reset_from_internal(data: dict | None) -> int | None:
    """Unix epoch of the quota reset in a ``/copilot_internal/user`` payload, or None."""
    if not isinstance(data, dict):
        return None
    for key in ("quota_reset_date_utc", "quota_reset_date"):
        val = data.get(key)
        if not isinstance(val, str) or len(val) < 10:
            continue
        try:
            y, m, d = int(val[0:4]), int(val[5:7]), int(val[8:10])
            return calendar.timegm((y, m, d, 0, 0, 0, 0, 0, 0))
        except ValueError:
            continue
    return None


def _fetch_copilot_quota(gh: str) -> tuple[int, float] | None:
    """The seat's live AI-Credit meter as ``(entitlement, credits_used)``; None if unusable.

    Reads ``/copilot_internal/user`` — the endpoint the editor plugins use — the only
    place the denominator can be learnt: it varies per plan (1,500 on an
    individual/faculty seat, other values on Business/Enterprise), so the configured
    budget is only ever a guess. Never raises.
    """
    return _quota_from_internal(_fetch_copilot_internal(gh))


def _gh_text(gh: str, args: list[str], timeout: int) -> str | None:
    """Run ``gh api ...`` and return stdout, None on any failure."""
    try:
        return subprocess.run(  # noqa: S603
            [gh, "api", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None


def _billing_items(gh: str, tm: time.struct_time) -> tuple[str, list[dict]] | None:
    """``(login, copilot line-items)`` from the billing API, None when it is unavailable.

    Fails (404/403) when the gh token lacks the ``user`` scope; the caller then falls back
    to ``/copilot_internal/user``.
    """
    login = _gh_text(gh, ["user", "--jq", ".login"], 20)
    if not login or not login.strip():
        return None
    login = login.strip()
    raw = _gh_text(
        gh, [f"/users/{login}/settings/billing/usage?year={tm.tm_year}&month={tm.tm_mon}"], 30
    )
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    items = [
        i
        for i in data.get("usageItems", [])
        if isinstance(i, dict) and i.get("product") == "copilot"
    ]
    return login, items


def fetch_copilot_usage(
    now: int | None = None, quota: int = 300, credit_quota: int | None = None
) -> CopilotUsage | None:
    """Fetch this month's Copilot usage via ``gh`` and cache it; ``None`` on failure.

    Queries the per-user enhanced-billing usage endpoint (AI-credit quantity + cost) and
    the premium-request endpoint, then ``/copilot_internal/user`` for the seat's live meter.
    When the billing call fails (the gh token lacks the ``user`` scope -> 404/403, or any
    other error) the snapshot is still built from ``/copilot_internal/user`` alone, which
    needs no extra scope. Best-effort and never raises: only when BOTH sources fail (or
    ``gh`` is missing) does it return ``None`` so callers degrade to the last cache.
    """
    now = int(time.time()) if now is None else now
    gh = _gh_exe()
    if not gh:
        return None
    tm = time.gmtime(now)
    billing = _billing_items(gh, tm)
    internal = _fetch_copilot_internal(gh)
    live = _quota_from_internal(internal)
    if billing is None and live is None:
        return None
    if credit_quota is None:
        try:
            credit_quota = config.load_config().copilot_credit_quota
        # pylint: disable=broad-exception-caught
        except Exception:  # noqa: BLE001 - fall back to the Business baseline budget
            credit_quota = 1900
    if billing is not None:
        login, items = billing
        snap = _summarize_copilot(items, tm.tm_year, tm.tm_mon, now)
        snap.premium_used = _fetch_premium_used(gh, login)
    else:
        snap = CopilotUsage(
            now,
            tm.tm_year,
            tm.tm_mon,
            sku="AI Credits",
            unit="AI credits",
            quantity=live[1] if live else 0.0,
            gross=0.0,
            net=0.0,
        )
    snap.premium_quota = max(1, quota)
    snap.premium_reset_at = _reset_from_internal(internal) or _next_month_reset(
        tm.tm_year, tm.tm_mon
    )
    # The seat's own entitlement + live meter beat both the configured guess and the
    # billing endpoint's up-to-a-day-stale quantity; fall back to them when unavailable.
    if live is not None:
        snap.credit_quota, snap.credits_used = max(1, live[0]), live[1]
        snap.quota_source = "api"
    else:
        snap.credit_quota = max(1, credit_quota)
        snap.quota_source = "config"
    _write_copilot_usage(snap)
    return snap


def read_copilot_usage() -> CopilotUsage | None:
    """Load the last cached Copilot snapshot, or ``None`` if absent/unreadable."""
    data = _load_json_dict(_copilot_usage_path())
    if data is None:
        return None
    try:
        return CopilotUsage(
            captured_at=int(data.get("captured_at", 0) or 0),
            year=int(data.get("year", 0) or 0),
            month=int(data.get("month", 0) or 0),
            sku=str(data.get("sku", "")),
            unit=str(data.get("unit", "")),
            quantity=float(data.get("quantity", 0) or 0),
            gross=float(data.get("gross", 0) or 0),
            net=float(data.get("net", 0) or 0),
            premium_used=float(data.get("premium_used", 0) or 0),
            premium_quota=int(data.get("premium_quota", 300) or 300),
            premium_reset_at=int(data.get("premium_reset_at", 0) or 0),
            credit_quota=int(data.get("credit_quota", 1900) or 1900),
            credits_used=float(data.get("credits_used", 0) or 0),
            quota_source=str(data.get("quota_source", "")),
        )
    except (TypeError, ValueError):
        return None


def _copilot_attempt_path() -> Path:
    """The refresh-attempt stamp: epoch of the last CLAIMED refresh, success or not."""
    return config.app_home() / "copilot_usage.attempt"


def _copilot_last_touch() -> int | None:
    """Newer of the cache's mtime and the attempt stamp; None when neither exists.

    The attempt stamp is what backs off a failing ``gh``: ``fetch_copilot_usage`` writes
    nothing on failure, so the cache's mtime alone would read "stale" on every tick.
    """
    newest: int | None = None
    try:
        newest = int(_copilot_usage_path().stat().st_mtime)
    except OSError:
        pass
    try:
        stamp = int(_copilot_attempt_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        stamp = None
    if stamp is not None and (newest is None or stamp > newest):
        newest = stamp
    return newest


def copilot_usage_stale(refresh_sec: float, now: int | None = None) -> bool:
    """True if no refresh happened or was attempted within ``refresh_sec`` (drives refresh).

    Age is taken from the NEWER of the cache's mtime and the attempt stamp written by
    :func:`claim_copilot_refresh`, so a failing fetch is retried once per window, not per
    tick. ``refresh_sec`` is chosen by :func:`adaptive_interval` at the call sites (daemon +
    TUI-spawned refresh): the idle ``copilot_usage_refresh_sec`` normally, or the shorter
    ``copilot_usage_refresh_active_sec`` while any job is actively working.
    """
    now = int(time.time()) if now is None else now
    last = _copilot_last_touch()
    if last is None:
        return True
    return (now - last) >= refresh_sec


def claim_copilot_refresh(refresh_sec: float, now: int | None = None) -> bool:
    """Claim the right to refresh the Copilot cache now; True for exactly one claimant.

    Called by the TUI usage tick and the daemon BEFORE they spawn/fetch. Under an
    exclusive flock on a sidecar lock it rechecks :func:`copilot_usage_stale` and, when
    stale, atomically writes the attempt stamp — so concurrent claimants (TUI + daemon)
    serialize and only the first one wins, and a failed fetch or a failed spawn still
    counts as an attempt for the whole window. The cache file (its mtime and
    ``captured_at``) is never touched here. An explicit ``ccc copilot-usage`` bypasses
    the claim. Never raises: an unwritable home answers False (no spawn storm either).
    """
    now = int(time.time()) if now is None else now
    stamp = _copilot_attempt_path()
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        with _flock(stamp.with_name(stamp.name + ".lock")):
            if not copilot_usage_stale(refresh_sec, now=now):
                return False
            fd, tmp_name = tempfile.mkstemp(
                dir=str(stamp.parent), prefix=stamp.name + ".", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(f"{now}\n")
                os.replace(tmp_name, stamp)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise
    except OSError:
        return False
    return True


def _fmt_credits(value: float) -> str:
    """Credits for the bar's emboss: a decimal while small, whole once it would widen the row."""
    return f"{value:.1f}" if value < 100 else f"{value:.0f}"


def render_copilot_usage(usage: CopilotUsage | None, now: int | None = None) -> Text:
    """Render the GitHub Copilot card as a single premium-request bar.

    The bar mirrors the other two providers' (used ÷ monthly quota, reset embossed
    inside, percentage flush-right), so all three cards read the same. The standalone
    "Premium requests" title line and the AI-credit/cost line beneath were dropped —
    the embossed "Resets in …" is enough.
    """
    from rich.text import Text  # pylint: disable=import-outside-toplevel

    now = int(time.time()) if now is None else now
    if usage is None:
        return Text("—\n(run `ccc copilot-usage` to populate)", style="grey50")
    text = Text()
    if usage.premium_reset_at:
        days = max(0, (usage.premium_reset_at - now) // 86400)
        reset = f"Resets in {days}d"
    else:
        reset = ""

    # Premium requests were retired for AI-Credit seats (that meter reads 0), so once
    # the active SKU is AI Credits draw the bar from credits used ÷ the seat's credit
    # entitlement, embossing ``used/quota`` so the denominator is visible on the card
    # (a wrong one is exactly how a 100%-consumed seat once read 50%). ``credits_used``
    # is the live meter; ``quantity`` is the billing endpoint's laggier stand-in.
    used = usage.credits_used or usage.quantity
    if usage.unit == "AI credits" and used > 0:
        quota = max(1, usage.credit_quota)
        pct = used / quota * 100
        credit_label = f"{_fmt_credits(used)}/{quota}cr"
        label = f"{reset} · {credit_label}" if reset else f"{credit_label} used"
    else:
        quota = max(1, usage.premium_quota)
        pct = usage.premium_used / quota * 100
        label = reset

    text.append_text(_bar_row(pct, _COPILOT_FILL, label=label, label_color=_COPILOT_FILL))
    text.rstrip()
    return text


# ── Google Antigravity (`agy`) ───────────────────────────────────────────────
#
# The Antigravity CLI meters itself through its own `/usage` slash command, which in
# print mode answers pure JSON and — verified 2026-09-18 — costs NOTHING: the reply
# carries `num_turns: 0` and `total_tokens: 0`, because the command is served by the CLI
# from the account's quota service, not by a model turn. That is what makes it cheap
# enough to poll on the daemon's schedule.
#
# The payload is `command.data.groups[].buckets[]`, one bucket per rate-limit window:
#
#     {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
#      "remaining_fraction": 0.994, "reset_time": "2026-09-25T10:07:15Z"}
#
# Two groups today — `gemini-weekly` (Gemini Flash/Pro) and `3p-weekly` (Claude Opus /
# Sonnet, GPT-OSS) — but the shape is a LIST and is read as one: a third group appearing
# must show up as a third bucket, not be silently dropped by a hard-coded pair of fields.
#
# **`remaining_fraction`, not a used fraction.** Everything else in this module counts
# what has been SPENT (`used_percentage`), so the conversion happens once, here, at the
# parse boundary — a bar drawn from a remaining fraction would read 100 % healthy on a
# dead account.
_AGY_USAGE_ARGS = ("-p", "/usage", "--output-format", "json")
_AGY_TIMEOUT_SEC = 30.0

# **A background probe must never start an interactive login.** With a revoked refresh
# token, print mode falls back to an interactive OAuth flow: it prints the sign-in URL
# on stderr, OPENS IT IN THE DEFAULT BROWSER and waits 60 s for the callback — one
# "Sign in with Google" tab per daemon refresh. agy has no flag to forbid that in print
# mode, and it does not open the URL via a `$PATH`-resolved `open` (a shim there is never
# called). Verified 2026-12-14 against a logged-out agy: with `SSH_CONNECTION` set, the
# same run prints the URL but opens NO tab, while the control run opened one — agy treats
# an SSH session as headless. `BROWSER` is pointed at a no-op on top, for any build that
# honours it. Belt and braces: the probe streams stderr and kills agy at the first
# login marker instead of sitting out its callback wait.
_AGY_HEADLESS_ENV = {"SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 0", "BROWSER": "/usr/bin/true"}
_AGY_LOGIN_MARKERS = (
    b"Authentication required",
    b"Please visit the URL to log in",
    b"accounts.google.com/o/oauth2",
    b"not logged into Antigravity",
    b"not signed in",
    b"authentication failed or timed out",
)
# `agy login --status` is the non-interactive check (exit 0 = signed in, ~1 s, never a
# browser): while the login-needed marker stands, it replaces the `/usage` probe, at most
# once per recheck interval, and the marker is dropped the moment it passes again.
_AGY_STATUS_ARGS = ("login", "--status")
_AGY_STATUS_TIMEOUT_SEC = 15.0
_AGY_LOGIN_RECHECK_SEC = 1800


@dataclass
class AgyBucket:
    """One Antigravity rate-limit window, converted to this module's conventions."""

    id: str  # "gemini-weekly" / "3p-weekly" — the payload's own bucket id
    group: str  # "Gemini Models" / "Claude and GPT models"
    label: str  # "Weekly Limit Remaining"
    window: str  # "weekly"
    used_percentage: float  # 100 - remaining_fraction*100
    resets_at: int  # Unix epoch from the payload's ISO `reset_time`


@dataclass
class AgyUsage:
    """A captured snapshot of every Antigravity quota bucket."""

    captured_at: int  # Unix epoch seconds when ccc fetched it
    buckets: list[AgyBucket]

    def bucket(self, bucket_id: str) -> AgyBucket | None:
        """The bucket with *bucket_id*, or ``None`` when the payload had none."""
        return next((b for b in self.buckets if b.id == bucket_id), None)


def _agy_usage_path() -> Path:
    return config.app_home() / "agy_usage.json"


def _agy_exe() -> str | None:
    """Resolve the ``agy`` binary, or ``None`` — a missing CLI is a degrade, not an error.

    Goes through the repo's external-dependency registry (``AGY_BIN`` override → ``$PATH``)
    with ``resolve``, not ``require``: this fetcher is best-effort behind an opt-in switch,
    so an absent Antigravity install must leave the last cache standing and say nothing,
    exactly as a missing ``gh`` does for the Copilot card.
    """
    # pylint: disable=import-outside-toplevel  # capability-scoped: nothing in the
    # registry may be imported or probed at module load (the extdeps convention).
    from extdeps import resolve

    from .external_deps import EXTERNAL_DEPS

    return resolve(EXTERNAL_DEPS["agy"])


def _parse_agy_usage(data: object, now: int) -> AgyUsage | None:
    """``agy -p /usage --output-format json`` → :class:`AgyUsage`, or ``None``.

    ``None`` means "this payload tells us nothing" — a non-SUCCESS status, no groups, or
    not one parseable bucket. Individual malformed buckets are skipped rather than failing
    the whole snapshot: one unreadable group must not blind the report to the other.
    """
    if not isinstance(data, dict):
        return None
    if str(data.get("status", "")) not in ("", "SUCCESS"):
        return None
    command = data.get("command")
    payload = command.get("data") if isinstance(command, dict) else None
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        return None
    buckets: list[AgyBucket] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name", ""))
        for raw in group.get("buckets") or []:
            if not isinstance(raw, dict):
                continue
            remaining = raw.get("remaining_fraction")
            if not isinstance(remaining, (int, float)):
                continue
            buckets.append(
                AgyBucket(
                    id=str(raw.get("id", "")),
                    group=name,
                    label=str(raw.get("name", "")),
                    window=str(raw.get("window", "")),
                    # Clamped: the service has no reason to report outside 0–1, but a
                    # negative "remaining" would otherwise render as a >100 % bar.
                    used_percentage=100.0 - max(0.0, min(1.0, float(remaining))) * 100.0,
                    resets_at=_iso_to_epoch(raw.get("reset_time")),
                )
            )
    if not buckets:
        return None
    return AgyUsage(captured_at=now, buckets=buckets)


def _write_agy_usage(snap: AgyUsage) -> None:
    payload = {
        "captured_at": snap.captured_at,
        "buckets": [
            {
                "id": b.id,
                "group": b.group,
                "label": b.label,
                "window": b.window,
                "used_percentage": b.used_percentage,
                "resets_at": b.resets_at,
            }
            for b in snap.buckets
        ],
    }
    path = _agy_usage_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _flock(path.with_name(path.name + ".lock")):
            _atomic_write_json(path, payload)
    except OSError:
        pass


def _agy_login_needed_path() -> Path:
    return config.app_home() / "agy_login_needed.json"


def agy_login_needed() -> int | None:
    """Epoch at which a probe last found agy signed out, or ``None`` when it is not.

    Set by :func:`fetch_agy_usage` on a login marker, cleared by the next successful
    fetch or a passing ``agy login --status`` recheck.
    """
    data = _load_json_dict(_agy_login_needed_path())
    if data is None:
        return None
    try:
        return int(data.get("detected_at", 0) or 0) or None
    except (TypeError, ValueError):
        return None


def _mark_agy_login_needed(now: int) -> None:
    path = _agy_login_needed_path()
    detected_at = agy_login_needed() or now
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _flock(path.with_name(path.name + ".lock")):
            # Rewritten on every failed recheck: the file's mtime is the last-check time.
            _atomic_write_json(path, {"detected_at": detected_at, "checked_at": now})
    except OSError:
        pass


def _clear_agy_login_needed() -> None:
    with contextlib.suppress(OSError):
        _agy_login_needed_path().unlink()


def _agy_env() -> dict[str, str]:
    """The probe's environment: the caller's, made headless (see :data:`_AGY_HEADLESS_ENV`)."""
    return {**os.environ, **_AGY_HEADLESS_ENV}


def _run_agy(argv: list[str], cwd: str, timeout: float) -> tuple[int | None, str, bool]:
    """Run one headless ``agy`` command → ``(returncode, stdout, login_needed)``.

    stdout and stderr are streamed under ``select`` so a login marker on either one ends
    the run at once (the whole process group is killed — agy may fork helpers): waiting
    out agy's 60 s OAuth callback would only hold the daemon tick. ``returncode`` is
    ``None`` when the run was cut short (marker, timeout) or could not start.
    """
    try:
        proc = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with  # killed in finally
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=_agy_env(),
            start_new_session=True,
        )
    except (subprocess.SubprocessError, OSError, ValueError):
        return None, "", False
    assert proc.stdout is not None and proc.stderr is not None  # noqa: S101  # Popen(PIPE)
    out, err = bytearray(), bytearray()
    bufs = {proc.stdout.fileno(): out, proc.stderr.fileno(): err}
    deadline = time.monotonic() + timeout
    login_needed = False
    finished = False
    try:
        while bufs and time.monotonic() < deadline:
            ready, _, _ = select.select(list(bufs), [], [], max(0.0, deadline - time.monotonic()))
            for fd in ready:
                chunk = os.read(fd, 65536)
                if not chunk:
                    del bufs[fd]
                    continue
                bufs[fd].extend(chunk)
            if any(m in out or m in err for m in _AGY_LOGIN_MARKERS):
                login_needed = True
                break
        finished = not bufs and not login_needed
        if finished:
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                finished = False
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(OSError):
                stream.close()
    rc = proc.returncode if finished else None
    return rc, out.decode("utf-8", errors="replace"), login_needed


def _agy_login_recheck(exe: str, sandbox: str, now: int) -> bool:
    """While the login-needed marker stands: ``True`` when agy is signed in again.

    At most one ``agy login --status`` per :data:`_AGY_LOGIN_RECHECK_SEC` (the marker's
    mtime is the last check); in between, and on any failure, the probe stays skipped.
    """
    try:
        last = int(_agy_login_needed_path().stat().st_mtime)
    except OSError:
        last = 0
    if now - last < _AGY_LOGIN_RECHECK_SEC:
        return False
    rc, _out, _login = _run_agy([exe, *_AGY_STATUS_ARGS], sandbox, _AGY_STATUS_TIMEOUT_SEC)
    if rc == 0:
        _clear_agy_login_needed()
        return True
    _mark_agy_login_needed(now)
    return False


def fetch_agy_usage(now: int | None = None) -> AgyUsage | None:
    """Ask the Antigravity CLI for its own quota and cache the answer.

    The ONE networked path for this provider (the CLI does the call). Best-effort in
    every failure mode — no binary, a timeout, a non-zero exit, unparseable JSON — and
    each one returns ``None`` with the previous cache untouched, because a provider we
    briefly could not measure must degrade to ``unknown``, never to "blocked".

    A signed-out agy is the one failure that is remembered: the run is killed at the
    login marker, :func:`agy_login_needed` starts answering, and further probes are
    skipped until a periodic ``agy login --status`` passes (see :data:`_AGY_HEADLESS_ENV`
    for why the probe can never open a browser).

    Runs in a temporary directory: ``agy`` treats its working directory as a workspace,
    and metering the account has no business touching the repo the caller happens to
    stand in.
    """
    now = int(time.time()) if now is None else now
    exe = _agy_exe()
    if not exe:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="ccc-agy-") as sandbox:
            if agy_login_needed() is not None and not _agy_login_recheck(exe, sandbox, now):
                return None
            rc, stdout, login_needed = _run_agy([exe, *_AGY_USAGE_ARGS], sandbox, _AGY_TIMEOUT_SEC)
    except OSError:
        return None
    if login_needed:
        _mark_agy_login_needed(now)
    if rc != 0 or login_needed:
        return None
    try:
        snap = _parse_agy_usage(json.loads(stdout), now)
    except (json.JSONDecodeError, ValueError):
        snap = None
    if snap is None:
        return None
    _write_agy_usage(snap)
    _clear_agy_login_needed()
    return snap


def read_agy_usage() -> AgyUsage | None:
    """Load the last cached Antigravity snapshot, or ``None`` if absent/unreadable."""
    data = _load_json_dict(_agy_usage_path())
    if data is None:
        return None
    raw_buckets = data.get("buckets")
    if not isinstance(raw_buckets, list):
        return None
    try:
        buckets = [
            AgyBucket(
                id=str(b.get("id", "")),
                group=str(b.get("group", "")),
                label=str(b.get("label", "")),
                window=str(b.get("window", "")),
                used_percentage=float(b.get("used_percentage", 0) or 0),
                resets_at=int(b.get("resets_at", 0) or 0),
            )
            for b in raw_buckets
            if isinstance(b, dict)
        ]
        captured_at = int(data.get("captured_at", 0) or 0)
    except (AttributeError, TypeError, ValueError):
        return None
    if not buckets:
        return None
    return AgyUsage(captured_at=captured_at, buckets=buckets)


def agy_usage_stale(refresh_sec: float, now: int | None = None) -> bool:
    """True if the cache is missing or older than ``refresh_sec`` (drives the refresh).

    Mirrors :func:`copilot_usage_stale`, mtime-based for the same reason: the file's age
    is what "how long since we last had a reading" means, and it survives a snapshot
    whose ``captured_at`` a future format change might move.
    """
    now = int(time.time()) if now is None else now
    try:
        mtime = _agy_usage_path().stat().st_mtime
    except OSError:
        return True
    return (now - int(mtime)) >= refresh_sec


# ── OpenCode Zen (free / priv) ───────────────────────────────────────────────
#
# Zen publishes NO meter, and that is a researched finding rather than a gap we did not
# look for (2026-09-19): `/zen/v1/{usage,billing,account,me,credits,limits}` all 404,
# `/zen/go/v1/usage` exists but answers `403 EntitlementError: OpenCode Go subscription
# required` for a pay-as-you-go key, and upstream has four open requests for a balance
# endpoint (anomalyco/opencode#10447, #10448, #16017, #44189). The prepaid balance lives
# in the web console behind an interactive login; the only balance signal an API key can
# see is the "Insufficient balance" error you get at $0.
#
# So the wallet figure has to come from two halves:
#
#   1. an ANCHOR the user reads off the console and records (`ccc quota -C 15`), and
#   2. what this machine has spent SINCE that anchor, which opencode records itself.
#
# Half 2 comes from `opencode.db`, per ASSISTANT MESSAGE:
#
#     {"role": "assistant", "cost": 0.01716885, "modelID": "gemini-3.7-flash",
#      "providerID": "opencode", "tokens": {...}, "time": {...}}
#
# Per message, not per session: `session.cost` is a running total stamped with the
# session's LAST model and LAST activity, so resuming a March session in September would
# move its whole history into September and file it under whatever model spoke last. The
# all-time sum of this field matches what `opencode stats` prints, to the cent.
#
# The figure is still only THIS MACHINE's spend, which is a lower bound on the wallet's
# real burn — measured against a console reading it accounted for about half of it.
# That is exactly why the anchor exists: the row is honest about starting from a number a
# human read, and only the delta since then is inferred.
_OPENCODE_DB_ENV = "CCC_OPENCODE_DB"  # test/override hook for the store's location
# Message tables opencode is known to keep its conversation in. Both exist in the
# current schema (`message` holds the rows; `session_message` is present and empty), so
# the reader picks whichever actually has rows instead of pinning one name and silently
# reporting $0.00 after the next migration.
_OPENCODE_MESSAGE_TABLES = ("message", "session_message")
_OPENCODE_SQLITE_TIMEOUT_SEC = 0.5  # busy timeout: a locked store must degrade, not hang
# Below this, a `time_created` is seconds rather than milliseconds. 1e11 s is year 5138
# and 1e11 ms is 1973, so nothing real sits near the boundary.
_OPENCODE_MS_FLOOR = 1e11


@dataclass
class OpencodeCredit:
    """A wallet balance a HUMAN read off the console, and when they read it."""

    usd: float
    at: int  # Unix epoch seconds


@dataclass
class OpencodeProbe:
    """The outcome of one free-tier request: did Zen serve it, and what did it say?"""

    at: int  # Unix epoch seconds
    ok: bool
    detail: str  # the provider's own words when it refused


@dataclass
class OpencodeUsage:
    """What this machine spent on OpenCode Zen, plus what the user told us about the wallet."""

    captured_at: int  # Unix epoch seconds when ccc read the store
    paid_usd_total: float  # all-time PAID Zen spend recorded on this machine
    paid_usd_since_credit: float  # …of which is newer than the credit anchor
    free_messages: int  # free-tier replies recorded on this machine (all time)
    credit: OpencodeCredit | None = None
    probe: OpencodeProbe | None = None


def _opencode_db_path() -> Path:
    """Where opencode keeps its store — ``$CCC_OPENCODE_DB`` wins, then XDG, then ~."""
    if override := os.environ.get(_OPENCODE_DB_ENV, "").strip():
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME", "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "opencode" / "opencode.db"


def _opencode_usage_path() -> Path:
    return config.app_home() / "opencode_usage.json"


def _opencode_live_table(con: sqlite3.Connection) -> str | None:
    """The message table this store writes to, or ``None`` for an unknown schema.

    A schema probe rather than a hard-coded name (the store has migrated before, and
    `session_message` already exists beside `message`): a candidate must be present and
    carry the two columns this reader needs, and a NON-EMPTY candidate beats an empty
    one — which is the whole live/legacy distinction here, since opencode does not keep
    two populated message tables at once.

    Emptiness is probed with ``limit 1``, never ``max(time_created)``: that column has no
    index of its own, so asking for its maximum SCANS the table — which was most of the
    0.4 s this reader used to cost, spent on choosing between two names.
    """
    present = {
        str(row[0]) for row in con.execute("select name from sqlite_master where type='table'")
    }
    fallback: str | None = None
    for name in _OPENCODE_MESSAGE_TABLES:
        if name not in present:
            continue
        columns = {str(row[1]) for row in con.execute(f"pragma table_info('{name}')")}
        if not {"data", "time_created"} <= columns:
            continue
        if con.execute(f"select 1 from {name} limit 1").fetchone():  # noqa: S608
            return name
        fallback = fallback or name
    # Every candidate is empty: still a readable store with zero spend, not an
    # unsupported schema.
    return fallback


def _opencode_spend(
    con: sqlite3.Connection, table: str, since_ms: int | None
) -> tuple[float, float, int] | None:
    """``(all-time paid USD, paid USD since *since_ms*, free replies)``, or ``None``.

    ``None`` means the rows were readable but UNRECOGNISABLE — a payload that no longer
    carries a `role` at all. Summing a field a migration removed would report $0.00 with
    total confidence, which is the one answer worse than admitting we do not know.

    One pass for both totals: the wallet needs the delta since the anchor, and a row with
    no anchor yet still needs a lower bound, and scanning the table twice for that would
    double the only cost this reader has.
    """
    total = since = 0.0
    free = rows = shaped = 0
    for stamp, blob in con.execute(f"select time_created, data from {table}"):  # noqa: S608
        rows += 1
        try:
            data = json.loads(blob)
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict) or "role" not in data:
            continue
        # Counted before the provider filter: it is the evidence that this payload is
        # still a shape we know how to read.
        shaped += 1
        if data.get("providerID") != "opencode" or data.get("role") != "assistant":
            continue
        try:
            cost = float(data.get("cost") or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        # Positive cost IS the definition of paid: the `-free` suffix is a naming
        # convention Zen rotates, and a model that billed nothing billed nothing.
        if cost <= 0:
            free += 1
            continue
        total += cost
        if since_ms is not None and int(stamp or 0) >= since_ms:
            since += cost
    return None if rows and not shaped else (total, since, free)


def fetch_opencode_usage(now: int | None = None) -> OpencodeUsage | None:
    """Re-read this machine's Zen spend and refresh the cache, keeping anchor and probe.

    Read-only in every sense the store can express (`mode=ro` URI, `query_only`, a busy
    timeout), and it NEVER raises: a missing file, a lock, a migration mid-flight or
    malformed JSON all return ``None`` and leave the previous cache alone, because a
    provider we briefly could not measure must degrade to ``unknown``, never to blocked.
    """
    now = int(time.time()) if now is None else now
    kept = _load_opencode_cache()
    credit = kept.credit if kept else None
    probe = kept.probe if kept else None
    path = _opencode_db_path()
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(
            f"file:{path}?mode=ro", uri=True, timeout=_OPENCODE_SQLITE_TIMEOUT_SEC
        )
    except sqlite3.Error:
        return None
    try:
        con.execute("pragma query_only=1")
        table = _opencode_live_table(con)
        if table is None:
            return None
        # The column has been milliseconds for as long as ccc has read it, but a unit
        # change would silently select EVERY row (or none), so the anchor is scaled to
        # what the data actually is — one row read by rowid, not a max() scan.
        sample = con.execute(
            f"select time_created from {table} order by rowid desc limit 1"  # noqa: S608
        ).fetchone()
        newest = int((sample or (0,))[0] or 0)
        since_ms = None
        if credit is not None:
            since_ms = credit.at * 1000 if newest >= _OPENCODE_MS_FLOOR else credit.at
        totals = _opencode_spend(con, table, since_ms)
        if totals is None:  # rows we could read but not recognise — see the helper
            return None
    except (sqlite3.Error, OSError, ValueError):
        return None
    finally:
        con.close()
    total, since, free = totals
    snap = OpencodeUsage(
        captured_at=now,
        paid_usd_total=round(total, 6),
        paid_usd_since_credit=round(since, 6),
        free_messages=free,
        credit=credit,
        probe=probe,
    )
    _write_opencode_usage(snap)
    return snap


def _write_opencode_usage(snap: OpencodeUsage) -> None:
    path = _opencode_usage_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _flock(path.with_name(path.name + ".lock")):
            _atomic_write_json(path, asdict(snap))
    except OSError:
        pass


def _load_opencode_cache() -> OpencodeUsage | None:
    data = _load_json_dict(_opencode_usage_path())
    if data is None:
        return None
    try:
        raw_credit = data.get("credit")
        raw_probe = data.get("probe")
        return OpencodeUsage(
            captured_at=int(data.get("captured_at", 0) or 0),
            paid_usd_total=float(data.get("paid_usd_total", 0) or 0),
            paid_usd_since_credit=float(data.get("paid_usd_since_credit", 0) or 0),
            free_messages=int(data.get("free_messages", 0) or 0),
            credit=(
                OpencodeCredit(usd=float(raw_credit["usd"]), at=int(raw_credit["at"]))
                if isinstance(raw_credit, dict)
                else None
            ),
            probe=(
                OpencodeProbe(
                    at=int(raw_probe["at"]),
                    ok=bool(raw_probe["ok"]),
                    detail=str(raw_probe.get("detail", "")),
                )
                if isinstance(raw_probe, dict)
                else None
            ),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def read_opencode_usage(
    now: int | None = None, refresh_sec: float | None = None
) -> OpencodeUsage | None:
    """This machine's Zen spend, from cache, re-reading the store when that has aged out.

    Unlike every other provider here the source is a LOCAL file, so the refresh needs no
    daemon and no opt-in switch: it costs one sqlite scan (22 ms warm, 0.2 s cold on a
    380 MB store, against the oracle's ~70 ms budget), and the cache keeps even that off
    the common path.
    """
    now = int(time.time()) if now is None else now
    if refresh_sec is None:
        refresh_sec = float(config.load_config().opencode_usage_refresh_sec)
    cached = _load_opencode_cache()
    if cached is not None and not opencode_usage_stale(refresh_sec, now):
        return cached
    return fetch_opencode_usage(now) or cached


def opencode_usage_stale(refresh_sec: float, now: int | None = None) -> bool:
    """True if the spend cache is missing or older than ``refresh_sec`` (mtime-based)."""
    now = int(time.time()) if now is None else now
    try:
        mtime = _opencode_usage_path().stat().st_mtime
    except OSError:
        return True
    return (now - int(mtime)) >= refresh_sec


def record_opencode_credit(usd: float, now: int | None = None) -> OpencodeUsage | None:
    """Anchor the wallet at *usd*, as read off the console, and re-measure from there.

    The anchor is a MEASUREMENT (a human read a number at a moment), not a setting, so it
    lives in the snapshot beside the spend it will be netted against — not in config.toml,
    where it would look like a preference and would be stale the moment money is spent.
    """
    now = int(time.time()) if now is None else now
    kept = _load_opencode_cache()
    snap = OpencodeUsage(
        captured_at=now,
        paid_usd_total=kept.paid_usd_total if kept else 0.0,
        paid_usd_since_credit=0.0,  # nothing has been spent since a reading taken now
        free_messages=kept.free_messages if kept else 0,
        credit=OpencodeCredit(usd=float(usd), at=now),
        probe=kept.probe if kept else None,
    )
    _write_opencode_usage(snap)
    # Re-read so the delta is measured against the store rather than assumed to be zero
    # (messages written in the same second as the anchor are still counted).
    return fetch_opencode_usage(now) or snap


def record_opencode_probe(
    ok: bool, detail: str = "", now: int | None = None
) -> OpencodeUsage | None:
    """Store the outcome of one free-tier request."""
    now = int(time.time()) if now is None else now
    kept = _load_opencode_cache()
    snap = OpencodeUsage(
        captured_at=kept.captured_at if kept else now,
        paid_usd_total=kept.paid_usd_total if kept else 0.0,
        paid_usd_since_credit=kept.paid_usd_since_credit if kept else 0.0,
        free_messages=kept.free_messages if kept else 0,
        credit=kept.credit if kept else None,
        probe=OpencodeProbe(at=now, ok=ok, detail=detail),
    )
    _write_opencode_usage(snap)
    return snap


# What the CLI says when Zen turned the free request down. Matched case-insensitively
# against the whole run, because the wording differs by path — `opencode run` logs
# "Rate limit exceeded. Please try again later." while the TUI shows "Free usage
# exceeded, subscribe to Go".
_OPENCODE_REFUSAL_MARKERS = ("rate limit exceeded", "free usage exceeded", "429")


def opencode_exe() -> str | None:
    """The OpenCode CLI: ``OPENCODE_BIN`` → ``$PATH`` → its installer's ``~/.opencode/bin``.

    The last step matters for the hourly probe agent: launchd's minimal PATH never
    contains ``~/.opencode/bin``, so a PATH-only lookup made every probe inconclusive.
    """
    override = os.environ.get("OPENCODE_BIN", "").strip()
    if override:
        return override if os.access(override, os.X_OK) else None
    found = shutil.which("opencode")
    if found:
        return found
    default = Path.home() / ".opencode" / "bin" / "opencode"
    return str(default) if os.access(default, os.X_OK) else None


def probe_opencode_free(model: str = "", timeout: float | None = None) -> tuple[bool | None, str]:
    """Ask the free tier for one word. ``(True|False|None, detail)``.

    ``True`` = Zen served it (headroom PROVEN — the one thing that lets the free row say
    `available` at all). ``False`` = it refused, in the provider's own words.
    ``None`` = inconclusive: no binary, or nothing decisive before *timeout*.

    **The output is streamed and the probe stops at the first decisive line**, because
    waiting for the process is not an option: when the tier is spent `opencode run` does
    not fail fast, it enters its own retry schedule and sits there (measured: the first
    refusal was logged 1.5 min in, and the process was still going at 90 s). Reading as it
    goes turns "served" into a two-second answer and keeps the refusal case bounded by the
    timeout rather than by opencode's backoff.

    A timeout still reports ``None``, never "blocked": a slow answer is not a refusal.

    This costs one FREE request and one CLI start, so it is never on the report's path —
    only `ccc quota -P` runs it.
    """
    live = config.load_config()
    model = model or live.opencode_free_model
    timeout = float(live.opencode_probe_timeout_sec) if timeout is None else timeout
    exe = opencode_exe()
    if not exe:
        return None, "opencode is not on PATH (nor OPENCODE_BIN, nor ~/.opencode/bin)"
    argv = [
        exe,
        "run",
        "-m",
        f"opencode/{model}",
        "--print-logs",
        "--log-level",
        "ERROR",
        "reply with the single word hallo",
    ]
    # A STABLE scratch directory, not a fresh temp one. opencode treats its working
    # directory as a project and initialises it on first use; in a brand-new directory
    # that init ran before the request and swallowed the whole timeout, while the same
    # probe in a warm directory had its answer in 5 s. It must also not be the repo the
    # caller happens to stand in — metering the tier is nobody's project.
    sandbox = config.app_home() / "opencode-probe"
    try:
        sandbox.mkdir(parents=True, exist_ok=True)
        return _read_opencode_probe(argv, str(sandbox), timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"could not run opencode ({exc})"


def _read_opencode_probe(argv: list[str], cwd: str, timeout: float) -> tuple[bool | None, str]:
    """Run *argv* and answer from the first decisive line, then kill it."""
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with  # killed in finally
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=cwd,
        start_new_session=True,
    )
    verdict: tuple[bool | None, str] = (None, f"nothing decisive within {timeout:.0f}s")
    try:
        assert proc.stdout is not None
        os.set_blocking(proc.stdout.fileno(), False)
        pending = ""
        while time.monotonic() < deadline:
            ready, _w, _x = select.select([proc.stdout], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            chunk = proc.stdout.read()
            if not chunk:
                if proc.poll() is not None:
                    break
                continue
            pending += chunk
            lines, _sep, pending = pending.rpartition("\n")
            decided = _opencode_probe_verdict(lines)
            if decided is not None:
                verdict = decided
                break
        else:
            verdict = (None, f"no answer within {timeout:.0f}s (the CLI retries when spent)")
        if (decided := _opencode_probe_verdict(pending)) is not None:
            verdict = decided
    finally:
        proc.kill()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.wait(timeout=5)
    return verdict


# What the CLI says when Zen turned the free request down. Matched case-insensitively,
# because the wording differs by path — `opencode run` logs "Rate limit exceeded. Please
# try again later." while the TUI shows "Free usage exceeded, subscribe to Go".
_OPENCODE_REFUSAL_MARKERS = ("rate limit exceeded", "free usage exceeded", "429")
# Noise a run prints before it says anything: the model header and the log lines
# themselves. Everything else on stdout is the model actually answering.
_OPENCODE_PROBE_NOISE = ("timestamp=", "> build", "level=")


def _opencode_probe_verdict(text: str) -> tuple[bool, str] | None:
    """Read a chunk of probe output: refused, served, or not yet decisive (``None``)."""
    lowered = text.lower()
    if any(marker in lowered for marker in _OPENCODE_REFUSAL_MARKERS):
        return False, _opencode_refusal_text(text)
    for line in text.splitlines():
        clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
        if clean and not any(noise in clean for noise in _OPENCODE_PROBE_NOISE):
            return True, clean[:120]
    return None


def _opencode_refusal_text(blob: str) -> str:
    """The provider's own refusal sentence out of a CLI run, trimmed for one table cell."""
    match = re.search(r"(?:AI_APICallError:\s*)?([^\"\n]*(?:limit|exceeded)[^\"\n]*)", blob, re.I)
    return (match.group(1).strip() if match else "refused")[:120]


# ── Muse Code (`muse`) ───────────────────────────────────────────────────────
#
# Meta's Muse Code CLI publishes no account meter either, but unlike Zen it WRITES DOWN
# everything the estimate needs, on this machine, in two places (researched 2026-09-20 on
# muse 1.3.0):
#
#   1. Every model step it makes is a `runtime.session` record in that session's
#      `session.jsonl` (`$XDG_DATA_HOME/muse/sessions/<yyyy>/<mm>/<dd>/<id>/`) whose
#      `event.kind == "model_completed"` carries the provider's own token counts and the
#      model that answered:
#
#          {"kind": "model_completed", "model": "muse-spark-1.3-contributor",
#           "usage": {"input_tokens": 30684, "cached_tokens": 30065, "output_tokens": 25,
#                     "cache_read_tokens": 30065, "cache_write_tokens": 0,
#                     "reasoning_tokens": 14}, ...}
#
#      `cached_tokens` is a SUBSET of `input_tokens` (the OpenAI shape, and muse's own
#      `/usage` panel agrees: its `Total` is Input + Output with Cached shown beside them,
#      not added). Reasoning tokens are a subset of output and are not priced separately.
#      Hidden child sessions — the memory/skill "reminder" agents muse spawns beside a
#      turn — log their own steps under `<session>/subagent/<id>/session.jsonl`; muse's
#      per-session panel leaves them out (`Subagents: none`), the bill does not, so this
#      reader walks them too and reads a little ABOVE the panels summed.
#
#   2. The price list is the provider's, cached verbatim by muse itself in
#      `model-catalog/*.json` (`rows[].cost = {input, output, cached}` in USD per million
#      tokens). Muse's `Cost (USD, est.)` is exactly these prices applied to those counts;
#      `_MUSE_FALLBACK_PRICES` carries the catalog as it stood when this was written, for a
#      machine whose muse has never fetched one.
#
# So the figure is muse's own estimate summed over EVERY session log on this machine,
# and its limits are the same as that panel's: an estimate at list price, this machine
# only, and a session run with `--no-session-log` leaves nothing to count.
#
# The scan is incremental: a session log is append-only, so a log whose (size, mtime)
# match the cache is not reopened. What is cached per log is its token tally PER MODEL,
# never a dollar figure — prices are applied when the row is built, so a catalog update
# re-prices history without re-reading it.
_MUSE_DATA_ENV = "CCC_MUSE_DATA"  # test/override hook for muse's data directory
_MUSE_SESSION_LOG = "session.jsonl"
# The one record kind that carries billable counts. Lines are tested for this substring
# before any JSON is parsed: a session log is dominated by ~100 KB instruction records,
# and decoding those to discard them was most of the cost of reading a log.
_MUSE_STEP_MARKER = '"model_completed"'
# USD per million tokens as (input, output, cached), the provider catalog of 2026-09-20.
# Used ONLY for a model the cached catalog does not name (or when there is no catalog).
_MUSE_FALLBACK_PRICES: dict[str, tuple[float, float, float]] = {
    "muse-spark-1.3-contributor": (0.10, 0.20, 0.002),
    "muse-spark-1.2-contributor": (0.10, 0.20, 0.002),
    "muse-spark-1.3": (1.25, 4.25, 0.15),
    "muse-spark-1.2": (1.25, 4.25, 0.15),
}
_MUSE_UNKNOWN_MODEL = "?"  # a step record with no model field


@dataclass
class MuseLogTally:
    """One session log's model steps, per model: ``[input, cached, output, steps]``."""

    size: int
    mtime: int
    models: dict[str, list[int]]


@dataclass
class MuseUsage:  # pylint: disable=too-many-instance-attributes  # a record, one field per figure
    """What this machine spent on Muse Code, at the provider's list prices."""

    captured_at: int  # Unix epoch seconds when ccc last walked the session logs
    est_usd_total: float  # every priced step on this machine, all time
    input_tokens: int  # all-time totals over every log (cached is a subset of input)
    cached_tokens: int
    output_tokens: int
    steps: int  # model steps counted (muse's panel calls them Turns)
    sessions: int  # session logs read, child sessions included
    models: list[str]  # every model that answered, most-used first
    unpriced: dict[str, int]  # model → steps that no price list covered (NOT in the sum)
    logs: dict[str, MuseLogTally]  # per-log tallies, the incremental-scan cache


def _muse_data_dir() -> Path:
    """Where muse keeps its state — ``$CCC_MUSE_DATA`` wins, then XDG, then ~."""
    if override := os.environ.get(_MUSE_DATA_ENV, "").strip():
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME", "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "muse"


def _muse_usage_path() -> Path:
    return config.app_home() / "muse_usage.json"


def _muse_prices(data_dir: Path) -> dict[str, tuple[float, float, float]]:
    """Model id → (input, output, cached) USD per million tokens.

    Muse's own catalog cache wins row by row; the built-in table fills in a model it does
    not name. A malformed catalog is simply not a catalog — the fallback still applies,
    because a price we could not read is not evidence that the tokens were free.
    """
    prices = dict(_MUSE_FALLBACK_PRICES)
    catalog_dir = data_dir / "model-catalog"
    try:
        files = sorted(catalog_dir.glob("*.json"))
    except OSError:
        return prices
    for path in files:
        data = _load_json_dict(path)
        for row in (data or {}).get("rows") or []:
            if not isinstance(row, dict):
                continue
            cost = row.get("cost")
            model = str(row.get("model_id") or "")
            if not model or not isinstance(cost, dict):
                continue
            try:
                prices[model] = (
                    float(cost.get("input", 0) or 0),
                    float(cost.get("output", 0) or 0),
                    float(cost.get("cached", 0) or 0),
                )
            except (TypeError, ValueError):
                continue
    return prices


def _muse_step_cost(tally: list[int], price: tuple[float, float, float] | None) -> float | None:
    """USD for one ``[input, cached, output, steps]`` tally, or ``None`` when unpriced.

    Cached tokens are billed at the cached rate INSTEAD of the input rate — they are a
    subset of the input count, so they are taken out of it first. Clamped, because a
    provider bug that reported more cached than input tokens must not produce a refund.
    """
    if price is None:
        return None
    inp, cached, out, _steps = tally
    cached = max(0, min(cached, inp))
    per_in, per_out, per_cached = price
    return ((inp - cached) * per_in + cached * per_cached + out * per_out) / 1_000_000


def _muse_read_log(path: Path) -> dict[str, list[int]] | None:
    """Tally one session log's model steps per model, or ``None`` if it cannot be read.

    Only lines carrying :data:`_MUSE_STEP_MARKER` are decoded. A line that has the marker
    but is not a step record (a compaction frame quoting one, a future record type) is
    skipped by the ``kind`` check, so the marker is a pre-filter and never the verdict.
    """
    models: dict[str, list[int]] = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if _MUSE_STEP_MARKER not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                event = (record.get("payload") or {}).get("event") or {}
                if not isinstance(event, dict) or event.get("kind") != "model_completed":
                    continue
                usage = event.get("usage") or {}
                if not isinstance(usage, dict):
                    continue
                tally = models.setdefault(
                    str(event.get("model") or _MUSE_UNKNOWN_MODEL), [0, 0, 0, 0]
                )
                tally[0] += _int_field(usage, "input_tokens")
                tally[1] += _int_field(usage, "cached_tokens")
                tally[2] += _int_field(usage, "output_tokens")
                tally[3] += 1
    except OSError:
        return None
    return models


def _muse_session_logs(data_dir: Path) -> list[Path] | None:
    """Every session log under *data_dir*, child sessions included; ``None`` = no store."""
    root = data_dir / "sessions"
    if not root.is_dir():
        return None
    try:
        return sorted(root.rglob(_MUSE_SESSION_LOG))
    except OSError:
        return None


def _muse_totals(
    logs: dict[str, MuseLogTally], prices: dict[str, tuple[float, float, float]]
) -> tuple[float, list[int], list[str], dict[str, int]]:
    """Fold per-log tallies into ``(usd, [input, cached, output, steps], models, unpriced)``."""
    by_model: dict[str, list[int]] = {}
    for entry in logs.values():
        for model, tally in entry.models.items():
            total = by_model.setdefault(model, [0, 0, 0, 0])
            for index, value in enumerate(tally[:4]):
                total[index] += int(value)
    usd = 0.0
    grand = [0, 0, 0, 0]
    unpriced: dict[str, int] = {}
    for model, tally in by_model.items():
        for index, value in enumerate(tally):
            grand[index] += value
        cost = _muse_step_cost(tally, prices.get(model))
        if cost is None:
            unpriced[model] = tally[3]
        else:
            usd += cost
    models = sorted(by_model, key=lambda name: -by_model[name][3])
    return usd, grand, models, unpriced


def fetch_muse_usage(now: int | None = None) -> MuseUsage | None:
    """Re-walk muse's session logs and refresh the cache; ``None`` when there is no store.

    Never raises: a missing data directory, an unreadable log or a half-written line all
    degrade — a log that cannot be read keeps its previous tally when it has one and is
    otherwise left out — because a provider we briefly could not measure must fall to
    ``unknown``, never to blocked.
    """
    now = int(time.time()) if now is None else now
    data_dir = _muse_data_dir()
    paths = _muse_session_logs(data_dir)
    if paths is None:
        return None
    kept = _load_muse_cache()
    previous = kept.logs if kept is not None else {}
    logs: dict[str, MuseLogTally] = {}
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        key = str(path.relative_to(data_dir))
        size, mtime = int(stat.st_size), int(stat.st_mtime)
        old = previous.get(key)
        if old is not None and old.size == size and old.mtime == mtime:
            logs[key] = old
            continue
        tallied = _muse_read_log(path)
        if tallied is None:
            if old is not None:
                logs[key] = old
            continue
        logs[key] = MuseLogTally(size=size, mtime=mtime, models=tallied)
    usd, grand, models, unpriced = _muse_totals(logs, _muse_prices(data_dir))
    snap = MuseUsage(
        captured_at=now,
        est_usd_total=round(usd, 6),
        input_tokens=grand[0],
        cached_tokens=grand[1],
        output_tokens=grand[2],
        steps=grand[3],
        sessions=len(logs),
        models=models,
        unpriced=unpriced,
        logs=logs,
    )
    _write_muse_usage(snap)
    return snap


def _write_muse_usage(snap: MuseUsage) -> None:
    path = _muse_usage_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _flock(path.with_name(path.name + ".lock")):
            _atomic_write_json(path, asdict(snap))
    except OSError:
        pass


def _load_muse_cache() -> MuseUsage | None:
    data = _load_json_dict(_muse_usage_path())
    if data is None:
        return None
    try:
        logs = {
            str(key): MuseLogTally(
                size=int(entry.get("size", 0) or 0),
                mtime=int(entry.get("mtime", 0) or 0),
                models={
                    str(model): [int(v) for v in tally]
                    for model, tally in (entry.get("models") or {}).items()
                },
            )
            for key, entry in (data.get("logs") or {}).items()
            if isinstance(entry, dict)
        }
        return MuseUsage(
            captured_at=_int_field(data, "captured_at"),
            est_usd_total=float(data.get("est_usd_total", 0) or 0),
            input_tokens=_int_field(data, "input_tokens"),
            cached_tokens=_int_field(data, "cached_tokens"),
            output_tokens=_int_field(data, "output_tokens"),
            steps=_int_field(data, "steps"),
            sessions=_int_field(data, "sessions"),
            models=[str(m) for m in data.get("models") or []],
            unpriced={str(k): int(v) for k, v in (data.get("unpriced") or {}).items()},
            logs=logs,
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def read_muse_usage(now: int | None = None, refresh_sec: float | None = None) -> MuseUsage | None:
    """This machine's Muse spend, from cache, re-walking the logs when that has aged out.

    Local files, so — like the OpenCode reader — no daemon and no opt-in switch: a walk
    costs one ``stat`` per session log plus a read of the logs that grew since last time,
    and the cache keeps even that off the common path.
    """
    now = int(time.time()) if now is None else now
    if refresh_sec is None:
        refresh_sec = float(config.load_config().muse_usage_refresh_sec)
    cached = _load_muse_cache()
    if cached is not None and not muse_usage_stale(refresh_sec, now):
        return cached
    return fetch_muse_usage(now) or cached


def muse_usage_stale(refresh_sec: float, now: int | None = None) -> bool:
    """True if the spend cache is missing or older than ``refresh_sec`` (mtime-based)."""
    now = int(time.time()) if now is None else now
    try:
        mtime = _muse_usage_path().stat().st_mtime
    except OSError:
        return True
    return (now - int(mtime)) >= refresh_sec
