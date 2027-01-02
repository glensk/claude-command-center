#!/usr/bin/env python3
"""Paths and user-tunable configuration.

Paths are resolved at call time (reading ``CLAUDE_HOME`` from the environment)
so tests can point the whole tool at a temporary directory. User tunables live
in ``~/.claude/command-center/config.toml`` and fall back to ``DEFAULTS``.
"""

from __future__ import annotations

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=too-many-lines  # one settings surface: DEFAULTS, accessors, load/save

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


import contextlib
import copy
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# Account resolution lives in the stdlib-only `usagecache` (the lean `ccc statusline`
# path, tp#1806 B2); re-exported so every `config.claude_home()` caller keeps working.
# A Claude account label feeds usage-cache filenames, so it must never contain a
# path separator: lowercase alphanumerics / dash / underscore, not starting with -/_.
from .usagecache import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    _ACCOUNT_LABEL_RE,
    claude_home,
    parse_claude_accounts,
)

# Config is a flat settings record — many fields is expected.
# pylint: disable=too-many-instance-attributes

#: Default ``auto_close_parked_patterns`` (tp#2978): canary runs by name/title, temp-dir
#: runs and agent worktrees (``.worktrees.noindex/…``) by name or cwd.
AUTO_CLOSE_PARKED_PATTERNS: tuple[str, ...] = (
    "name:*canary*",
    "name:*.noindex*",
    "cwd:*/tmp/*",
    "cwd:*.noindex*",
)

#: Default ``codex_debate_part_brief_kib``: the cap on one ASSEMBLED incremental part brief
#: (plan excerpt plus round brief) in KiB. Every part excerpt repeats the plan's context,
#: verification and box index, so a typical plan's parts outgrow a smaller cap at any
#: chunk size. Observed cost: a median of about 5 % of the 5-hour window per call for
#: 0.5 KB and 10.7 KB briefs alike (small sample, an observation, not a guarantee). The
#: runner's own fallback must say the same value.
CODEX_DEBATE_PART_BRIEF_KIB_DEFAULT = 32

DEFAULTS: dict[str, object] = {
    "idle_timeout_min": 60,  # auto-close interactive sessions idle longer than this
    "kill_closes_tab": False,  # the daemon reap also closes the iTerm/tmux/Ghostty tab
    # Terminal launcher for resume/start-job: "iterm" | "ghostty" | "term-open" | "tmux".
    # "iterm" = iTerm2 tabs (AppleScript, macOS); "ghostty" = Ghostty tabs (AppleScript,
    # macOS); "term-open" = the external launcher command `term_open_cmd` (it picks the
    # terminal and answers one JSON line, see docs/reference.md "Where did it land?");
    # "tmux" = windows in the persistent "ai" tmux session. With a GUI launcher but no
    # osascript on PATH (Linux/Termux/SSH-only box) the tmux path engages automatically
    # for callers that permit tmux. An unknown value means "iterm" (one warning).
    "launcher": "iterm",
    # The command `launcher = "term-open"` runs (split like a shell word list; looked up on
    # PATH): `<cmd> open -j -r <id> [-d DIR] [-e KEY=VAL]... -c <program>`.
    "term_open_cmd": "term-open",
    # ``claude --effort`` passed at job launch (start-job, both first-launch and resume
    # paths) so effort never depends on settings.json's effortLevel (unset there = high).
    # One of low|medium|high|xhigh; "" omits the flag (settings.json decides again).
    "launch_effort": "xhigh",
    "stale_days": 7,  # no effect; kept so that a config.toml which carries it stays valid
    "deadline_warn_days": 2,  # amber badge / alert this many days before a deadline
    # The ONE route for every headless LLM call ccc makes (AIM score/met, summaries,
    # drift, sub-goal derive/grade, short-aim). The command receives the full prompt on
    # stdin and returns model text on stdout, with
    # CCC_LLM_PURPOSE / CCC_LLM_NOTE exported so a router can log or route per action.
    # Normally: `ai prompt -R judge -p "$CCC_LLM_PURPOSE"`. Non-zero/empty output fails
    # the call; ccc never picks a fallback provider. "" = disabled.
    "llm_custom_command": "",
    # alert channels: "auto" (native desktop notifier per platform), "macos", "linux", "slack".
    # Default "auto" -> osascript on macOS, notify-send (libnotify) on Linux.
    "notify": ["auto"],
    "statusline_enabled": True,  # render the "Done when:" status line
    "reap": False,  # daemon auto-closes idle sessions (INERT: off until `ccc init`)
    # Throwaway PARKED sessions (canaries, temp-dir runs, agent worktrees) are marked done
    # AND archived by the reconcile pass the moment they park, so they never pollute the
    # dashboard (`autoclose.py`, tp#2978); a handed-off one too once its successor chain
    # ends in a matching row that is not live. INERT: off until opted in. The patterns are
    # "field:glob" entries, case-insensitive: `name:` tests the name/title (name, aim,
    # short aim), `cwd:` the working directory with a trailing "/" (`cwd:*/tmp/*` covers
    # /tmp/…, /private/tmp/… and any …/tmp/… segment).
    "auto_close_parked": False,
    "auto_close_parked_patterns": list(AUTO_CLOSE_PARKED_PATTERNS),
    "summarize": False,  # daemon regenerates summary + next-step via the LLM (INERT: off)
    "max_summaries_per_run": 3,  # cap LLM calls per daemon pass (cost guard)
    "autoprogress": False,  # daemon auto-derives + auto-checks sub-goals for AIM sessions (INERT)
    "max_autoprogress_per_run": 3,  # cap auto-progress LLM passes per daemon run (cost guard)
    "grade_on_turn": False,  # grade progress right after each turn (detached) (INERT: off)
    "grade_debounce_sec": 30,  # min seconds between after-turn grader spawns per session
    "assess_aim_on_turn": False,  # self-assess "is the AIM fulfilled?" after each turn (INERT)
    "max_aim_assess_per_run": 3,  # cap AIM-met assessments per daemon fallback pass (cost guard)
    "aim_history": True,  # /aim (N) labels, first-AIM anchor, old ====> new (False = "/aim: X")
    "aim_intercept": True,  # UserPromptSubmit sets "/aim <text>" itself: no model turn
    "aim_intercept_block": True,  # True: swallow `/aim` (no turn; CC shows "blocked by hook")
    # UserPromptSubmit runs /cwork-to-cpriv-cache-write-hit & co itself: no model turn
    "switch_intercept": True,
    "aim_on_main_line": False,  # `ccc aim --format bar` prefixes "🎯 <aim>" (status-line row 1)
    "aim_in_tab_title": False,  # iTerm tab title "<badge> <AIM words>" (no tp#N run)
    # retired (tp#3467 B8): the tab title IS the OSC 2 window title; read and ignored
    "aim_in_window_title": False,
    # UserPromptSubmit asks Claude Code to name the session (its peer name) after the
    # user's AIM words (hook `sessionTitle`; INERT: off, renames running sessions)
    "peer_name_from_aim": False,
    "aim_score": True,  # NN% AIM-specificity chip + daemon backfill (False = none)
    "aim_score_threshold": 50,  # AIM specificity < this (0..100) => vague: red tag
    "aim_score_on_set": False,  # refine the AIM score with an LLM call when the AIM changes (INERT)
    "verify_subgoals_llm": False,  # also LLM-verify each derived sub-goal is checkable (extra cost)
    "adapt_subgoals_on_aim_change": True,  # nudge the agent to re-align an adaptive checklist
    "drift_check": False,  # run the impartial drift checker after a sub-goal change (INERT: off)
    # Which AIM revision the narrow /aim column (TUI + `ccc ls`) renders: "first" = the
    # done-condition as ORIGINALLY typed (revision (1)) so the column is a stable job
    # identity while the AIM is sharpened; "latest" = the current AIM. Either way the
    # current AIM stays in the status line, the detail pane and `ccc aim-history`.
    "aim_column": "first",
    "short_aim": False,  # derive a short scannable AIM label for the /aim column (INERT: off)
    "usage_refresh_sec": 5.0,  # TUI usage-card re-read/render cadence (drives the refresh timer)
    "copilot_usage": False,  # show a GitHub Copilot month-to-date usage card (gh API) (INERT: off)
    "copilot_usage_refresh_sec": 900,  # min sec between idle gh billing refreshes (cost guard)
    # While any job is WORKING/SNOOZED the Copilot fetch throttle drops to this shorter
    # "active" interval so the card tracks reality more closely; 0 or ≥ idle disables it.
    "copilot_usage_refresh_active_sec": 300,  # active-work gh billing throttle (~1/3 of idle)
    "copilot_model": "gpt-6.1-terra",  # default model for /copilot delegation + Copilot card title
    "copilot_card_title": "Copilot",  # Copilot usage-card title prefix (before the model)
    # Monthly AI-Credit budget the card's bar is drawn against once the seat is on
    # usage-based (AI Credits) billing — premium requests were retired 2026-06, so
    # that meter reads 0. GitHub's API exposes no allowance figure, so this is a
    # chosen budget: 1,900 credits/user/mo, the documented Copilot Business
    # per-user baseline. Set it to whatever your seat is actually allotted.
    "copilot_credit_quota": 1900,
    # Google Antigravity quota: run the CLI's own `/usage` command (`agy -p /usage
    # --output-format json`) and cache what it reports, so `ccc quota` can rank the agy
    # rung the same way it ranks Copilot and the Claude seats. The call spends NO tokens
    # (`num_turns: 0`) — the cost it guards is the ~3 s process spawn, hence the throttle.
    # It feeds the `ccc quota` report only; there is no agy usage CARD.
    "agy_usage": False,  # run `agy -p /usage` to meter the Antigravity account (INERT: off)
    "agy_usage_refresh_sec": 900,  # min sec between idle agy `/usage` runs
    # While any job is WORKING/SNOOZED the throttle drops to this shorter "active"
    # interval; 0 or >= idle disables the speed-up (same contract as the Copilot pair).
    "agy_usage_refresh_active_sec": 300,  # active-work agy `/usage` throttle (~1/3 of idle)
    # OpenCode Zen: it publishes NO quota or balance API (every /zen/v1 usage endpoint
    # 404s, /zen/go/v1/usage is 403 without a Go subscription, and upstream has four open
    # requests for a balance endpoint), so the wallet is reconstructed from two halves:
    # the balance YOU read off the console (`ccc quota -C 15`, stored as a measurement in
    # opencode_usage.json) and what this machine has spent since, read from opencode's own
    # sqlite store. `opencode_credit_usd` is the full top-up — the bar's denominator, and
    # the only part that is a preference. 0 = no bar; there is no honest default, since
    # Zen's own $5 -> $20 is wallet auto-reload, not an allowance.
    "opencode_credit_usd": 0.0,  # what a full Zen top-up is worth, in USD (0 = no bar)
    "opencode_usage_refresh_sec": 900,  # min sec between sqlite re-reads of opencode spend
    # The free tier has no meter either, but it CAN be asked: one free request either is
    # served or is refused. `ccc quota -P` does that; these two govern it. The timeout is
    # load-bearing — a spent free tier makes `opencode run` enter its own retry schedule
    # and sit there for minutes rather than failing fast.
    # Only the fallback for -P (Zen rotates these). A free tier: no private text goes there.
    "opencode_free_model": "deepseek-v4.1-flash-free",
    # 150 s, not 30: when the tier is spent the CLI hangs on its first attempt for
    # ~90 s before it logs anything, so a shorter cap reports "inconclusive" every
    # single time it matters. A SERVED request still answers in seconds — the probe
    # streams the output and stops at the first decisive line.
    "opencode_probe_timeout_sec": 150,  # cap on one -P probe
    "opencode_probe_ttl_sec": 3600,  # how long a probe's verdict governs the free row
    # Muse Code (Meta's CLI): no account meter, but every model step it makes is written
    # to its own session logs with the provider's token counts, and the provider's price
    # list is cached beside them — so `ccc quota` sums muse's own `Cost (USD, est.)` over
    # every session on this machine. `muse_budget_usd` is what that sum is measured
    # against: the bar's denominator, and reaching it BLOCKS the row as local policy
    # (`blocked_by="budget"`). 0 = no bar, spend reported as text only.
    "muse_budget_usd": 20.0,  # what Muse spend is measured against, in USD (0 = no bar)
    "muse_usage_refresh_sec": 900,  # min sec between walks of muse's session logs
    # Claude /usage OAuth fetch: keep each account's usage card in step with `claude`'s
    # own /usage (incl. any weekly model-scoped window the status line never carries) by
    # fetching the OAuth usage endpoint out-of-band (reads the CLI's keychain token).
    # RENDER stays gated by usage_card_private/_work; this gates only the FETCH.
    "claude_usage": False,  # fetch the Claude /usage OAuth endpoint (INERT: off)
    "claude_usage_refresh_sec": 600,  # min sec between idle OAuth usage fetches per account
    # While any job is WORKING/SNOOZED the fetch throttle drops to this shorter "active"
    # interval so the cards track reality more closely; 0 or ≥ idle disables the speed-up.
    "claude_usage_refresh_active_sec": 200,  # active-work OAuth usage throttle (~1/3 of idle)
    # Live OpenAI Codex usage: fetch ChatGPT's own usage endpoint (the numbers its
    # Settings -> Usage page shows) with the token in `$CODEX_HOME/auth.json`, instead of
    # only replaying the rate_limits blocks Codex leaves in its rollout files (which are
    # as old as the last Codex turn). RENDER stays gated by usage_card_codex/_codex_private.
    #
    # It is ALSO the Codex routing FEEDBACK switch (plan D6, tp#212). ON: the runner
    # refreshes the attempted seat's live figures after every attempt (and every stale
    # candidate once, before selection), so ``codex_seat_policy = "fill"`` re-ranks on
    # fresh evidence. OFF: ``codex-in-claude run`` drops
    # ``--ephemeral`` (they stay UNJOURNALLED) so codex's own rollout file carries the
    # ``rate_limits`` block that measures the seat — the ``codex exec --json`` stream
    # carries none (verified live 2026-09-09, debate O2). ``run --ephemeral`` forces the
    # old, unmeasurable behaviour back.
    "codex_usage": False,  # fetch the live chatgpt.com Codex usage endpoint (INERT: off)
    "codex_usage_refresh_sec": 600,  # min sec between idle live Codex usage fetches per home
    # While any job is WORKING/SNOOZED the fetch throttle drops to this shorter "active"
    # interval so the cards track reality more closely; 0 or >= idle disables the speed-up.
    "codex_usage_refresh_active_sec": 200,  # active-work Codex usage throttle (~1/3 of idle)
    # A SECOND CODEX_HOME holding another ChatGPT login, e.g. "~/.codex-private" (create
    # it with `CODEX_HOME=~/.codex-private codex login`). Empty (the default) => no second
    # Codex card at all: it is absent, not merely collapsed.
    "codex_home_private": "",
    # THIRD and further ChatGPT logins, one ``"label=path"`` entry each (same shape as
    # ``claude_accounts``), e.g. ``["de=~/.codex-de"]``. Each entry adds its own green
    # usage card (chords t6..t8, in config order) and its own ``codex:<label>`` quota row,
    # so an account pin on that home is honoured. Labels are validated
    # ``^[a-z0-9][a-z0-9_-]*$`` and may not re-use the fixed ``default``/``private``.
    "codex_homes_extra": [],
    # The ORDER every Codex consumer tries the seats in: labels of
    # ``quota._canonical_codex_homes`` (``default`` / ``private`` / a
    # ``codex_homes_extra`` label), e.g. ``["private", "de", "default"]``. Empty (the
    # default) = the canonical order default -> private -> extras. Unknown labels are
    # ignored; a configured seat missing from the list is appended in canonical order.
    # Under the default ``fill`` policy this is the TIEBREAK / display order; under
    # ``order`` it is the ranking itself, and a non-empty order then makes the
    # ``codex-in-claude home`` account pin INERT for selection.
    "codex_seat_order": [],
    # HOW the seats are ranked (the maintainer's routing ruling, 2026-09-09):
    #
    # ``fill``  (the default) — spend the seat whose WEEKLY allowance resets soonest, so
    #   an allowance that is about to renew is used up instead of wasted. Seats whose
    #   weekly resets fall within 12 h of each other are one cohort and are filled
    #   equally (least-used first, then round-robin); ``codex_seat_order`` is only the
    #   deterministic tiebreak and the display order.
    # ``order`` — the strict 2026-09-04 behaviour: try the seats in ``codex_seat_order``,
    #   full stop. Kept as the operational escape hatch.
    #
    # Anything else falls back to ``fill`` with one stderr note. Set it with
    # ``codex-in-claude policy fill|order`` (or ``ai set codex-policy``).
    "codex_seat_policy": "fill",
    # A seat SHARED with a colleague on alternating weeks: one
    # ``"label=YYYY-MM-DD@IANA_ZONE:name,name[,name…]"`` entry per seat, e.g.
    # ``["default=2026-09-14@Europe/Zurich:alice,bob"]``. The date is the MONDAY of the
    # week the FIRST name holds the seat; the names take turns week by week in that
    # order, forever, forwards and backwards from it. Weeks are ``[Monday 00:00, next
    # Monday 00:00)`` IN THAT ZONE (never the process's local zone — travel, or another
    # consumer's ``TZ``, must not move the boundary), so the zone is REQUIRED.
    #
    # During somebody else's week the seat is a BLOCKED quota row (``blocked_by="rota"``)
    # for every Codex consumer — the ranking, the pin, the probe, `headroom`, `-Q`, a
    # registered ``$CODEX_HOME``, a journal resume — overridable only by a human
    # ``/switch <seat>!`` or by editing this key. An entry ccc cannot read, or one whose
    # names do not contain ``codex_seat_rota_me``, blocks that seat too: failing OPEN
    # would bill a colleague's week. Set it with ``codex-in-claude rota set``.
    "codex_seat_rota": [],
    # WHICH of those names is this machine's operator. Any syntactically valid name
    # (``^[a-z0-9][a-z0-9_-]*$``); membership is decided PER SEAT, so a rota whose names
    # do not list this one is never ours. Empty (the default) is fine while no seat is on
    # a rota, and fail-closed the moment one is. Set it with ``codex-in-claude rota me``.
    "codex_seat_rota_me": "",
    # Extra names `/switch <seat>` (ccc codex-switch) accepts for a seat, one
    # ``"alias=label"`` per entry, e.g. ``["work=default", "gl=private"]``. The labels
    # themselves and the login e-mails are always accepted; aliases are case-insensitive.
    "codex_seat_aliases": [],
    # DEBATE START CAPS (tp#619, 2026-09-26): a Codex debate may START only on a seat
    # whose five-hour window is BELOW the debate's cap, and only on a seat listed here.
    # ``codex-in-claude debate-seat`` is the one evaluator (tp's drive/open/autopilot and
    # ``codex-review.py`` round 1 all ask it). The ``codex_debate_*`` keys are validated
    # TOGETHER and fail CLOSED: a malformed entry, a cap outside 1..100, a label that names no
    # registered seat, or an existing config.toml that does not parse makes every
    # verdict ``unknown`` (a refusal) instead of silently falling back to defaults.
    #
    # ``codex_debate_seats``: the labels (or ``codex_seat_aliases`` names) a debate
    #   PREFERS (tp#2672 B2) — a preference ORDER, never an allowlist. Under
    #   ``codex_seat_policy = "order"`` the listed seats come first in list order, then
    #   every other registered seat in ``codex_seat_order`` order. Under ``"fill"``
    #   (tp#2904 B1) it is only a tiebreak INSIDE one weekly-reset cohort: the pin, then
    #   cohort 1..n (the seat renewing next first), then the unmeasured seats stay as
    #   ranked, refusal canaries last. Eligibility is live (plan type, same-model
    #   refusals, quota), never this list. Empty = the routing order as it is.
    "codex_debate_seats": [],
    # The two tiers: ``strict`` (security-relevant, PRI=high, or a big repo below) and
    # ``default`` (everything else). A seat at or above the cap is ``capped``.
    "codex_debate_cap_strict_pct": 70,
    "codex_debate_cap_default_pct": 75,
    # Per-seat overrides, one ``"label=<strict>/<default>"`` entry each, e.g.
    # ``["de=65/72"]``.
    "codex_debate_seat_caps": [],
    # Repositories that force the strict tier: full ``category/repo`` or a bare repo name.
    "codex_debate_big_repos": [],
    # MID-DEBATE pause point (tp#620): before every round after the first,
    # ``debate-seat -c <seat>`` checks the debate's CURRENT seat. At or above this
    # five-hour percentage it is no longer continued: a tool-chosen seat FAILS OVER to
    # another allowed seat below its start cap, a hand-set ``$CODEX_HOME`` (and a pool
    # with no such seat) PAUSES until a seat clears. The effective point may be LOWER
    # than this: once ccc has >= 10 measured debate-round costs it is
    # ``min(codex_debate_pause_pct, 100 - 1.1 x P95)``. 1..100, validated with the keys
    # above (fail closed).
    "codex_debate_pause_pct": 90,
    # START windows (2026-11-30 policy): the five-hour window keeps a RESERVE — a debate
    # never starts on a seat with less than this many percent of its 5h window left (on
    # top of the tier cap above; the stricter of the two wins). 0..100, 0 = off.
    "codex_debate_five_hour_reserve_pct": 30,
    # The weekly window only needs a small FLOOR: a debate starts, and keeps going, while
    # at least this many percent of the week are left; a week that runs out mid-debate
    # is handled by the pause/failover above. 3 % is a first guess TO BE VALIDATED BY
    # MEASUREMENT (``debate-seat -j`` reports ``cost_stats``: per-model median/P95 of a
    # round and of a whole debate). 0..100, 0 = off.
    "codex_debate_weekly_floor_pct": 3,
    # INCREMENTAL debate (tp#2992): when a whole-plan debate would not fit the seats'
    # windows, debate the plan in PARTS instead of refusing. INERT: off until the
    # calibration lands. ``codex_debate_part_boxes`` caps the boxes of one part (1..50),
    # ``codex_debate_part_brief_kib`` the size of one assembled part brief in KiB (2..64,
    # default :data:`CODEX_DEBATE_PART_BRIEF_KIB_DEFAULT`, which documents the measured
    # cost); both validated with the keys above (fail closed).
    "codex_debate_incremental": False,
    "codex_debate_part_boxes": 5,
    "codex_debate_part_brief_kib": CODEX_DEBATE_PART_BRIEF_KIB_DEFAULT,
    # MODEL REFUSAL TTL (tp#2672 B1): a ``refused:model`` attempt keeps THAT (seat, model)
    # pair out of routing for this many hours — never the whole seat. A later ``ok`` run
    # of the same model on the seat clears it early; after half the TTL the pair gets ONE
    # read-only canary attempt. A number of hours in (0, 720], validated by
    # :func:`codex_model_refusal_ttl_h` (a bad value falls back to the default).
    "codex_model_refusal_ttl_h": 24,
    # RELAY ACCOUNT SWITCH (tp#2149): a relay successor (``ccc quota -n``) stays on its
    # predecessor's Claude account and switches only when that account is PROVEN at/over
    # ``relay_switch_weekly_pct`` on one of ``relay_switch_windows`` (until it ends) or
    # observed blocked, AND another account is available and fresh below the same
    # threshold on those windows. Default: the weekly window at 98 %, so a full five-hour
    # window never moves a relay. Percent 1..100; windows a non-empty subset of
    # ``RELAY_SWITCH_WINDOW_NAMES``. Validated by :func:`relay_switch_policy` (fail closed:
    # a bad value makes the pick exit 2 instead of guessing).
    # This pair is THE seat-full threshold (tp#2877) for relays, staff starts and hand
    # starts: ``ccc quota -j`` judges every Claude row with it and publishes ``seat_full``
    # / ``seat_full_pct`` per row and ``seat_full_pct`` / ``seat_full_windows`` on top;
    # there a bad value fails OPEN (``seat_full`` false, the why in ``reason``).
    "relay_switch_weekly_pct": 98,
    "relay_switch_windows": ["seven_day"],
    # Multi-account Claude Code. ``claude_accounts`` maps labels to config dirs, one
    # ``"label=path"`` entry per line (list[str] so save_config round-trips it). Empty
    # (the default) ⇒ a single ``{"private": claude_home()}`` account, i.e. today's
    # behaviour. Labels are validated ``^[a-z0-9][a-z0-9_-]*$``.
    "claude_accounts": [],
    # Launch profiles: ``"label=executable"`` entries (list[str]). A job created with
    # ``ccc new-job -L <label>`` starts its interactive ``claude`` through that ONE
    # executable (a PATH name or an absolute path; no args, no env, no shell) instead of
    # the bare ``claude`` — e.g. a billing wrapper. Labels are ``[a-z0-9-]{1,32}``. Empty
    # (the default) ⇒ no profile exists and ``-L`` is refused. Fail closed: a label that
    # no longer resolves at launch REFUSES the launch, it never falls back to ``claude``.
    "claude_launch_profiles": [],
    # Identity hard-link for the usage cards: ``"label=email"`` entries, same shape as
    # ``claude_accounts``. WHICH config dir a label points at is a path; WHICH Claude
    # account is actually logged into that dir can drift (a bare `/login` in the wrong
    # shell silently swaps it) — this pins the "Claude (work)"/"(private)" cards to
    # an ACTUAL email address instead, so the right numbers show under the right card
    # even after such a drift. Empty (the default) ⇒ no hard link, today's pure
    # path-based behaviour (see ``accounts.resolve_card_label``).
    "claude_account_emails": [],
    # Account labels that must no longer host a session (a seat that was given up but may
    # still be logged in), e.g. ``["work"]``. A listed label stays configured — its old
    # sessions keep resolving — but ``ccc job-account -j`` reports it ``usable: false``
    # with ``reason: "disabled"``, so a resume picker defaults its sessions elsewhere.
    # Empty (the default) ⇒ every configured account is judged by its login alone.
    "claude_accounts_disabled": [],
    # When each paid subscription renews, so a card can advertise its own cancel-by date:
    # ``"card=YYYY-MM-DD"`` entries over the four cards in ``SUBSCRIPTION_CARDS``, e.g.
    # ``["claude_private=auto", "codex_private=2026-09-30"]``. The date is appended to
    # that card's border title as `` -> 30.9`` (Swiss D.M; a ``!`` marks one already
    # past). ``auto`` derives it instead of pinning it — from the billing anniversary in
    # Claude's OAuth profile, or from the ChatGPT id_token's subscription claim. Empty
    # (the default) ⇒ no card carries a date and no profile endpoint is ever called.
    "subscription_ends": [],
    # Monthly Anthropic API credits a Claude plan grants to a linked Console org, shown by
    # `ccc quota` under the provider table: ``"label=usd:N,day:D[,from:YYYY-MM-DD]"`` per
    # Claude account label, e.g. ``["private=usd:200,day:26,from:2026-10-09"]``. ``usd`` =
    # grant per cycle, ``day`` = day of month the cycle turns over (the grant expires and
    # the next lands; clamped in short months), ``from`` = first grant (before it only the
    # next grant is shown). Optional ``name:<word>`` names the row in `ccc quota`,
    # ``label:<words>`` starts the TUI card's bar (default "API PROMO"). No API exposes
    # the remaining balance; without a source (below) the report says ``balance: n/a``.
    # Empty (the default) ⇒ no line.
    "claude_api_credits": [],
    # Where each account's balance or spend is read from. ``"label=balance_json:<path>"``
    # — a MEASURED balance: a JSON file the user's own scraper writes from the Console
    # billing page (remaining promo credit, grant, expiry, purchased balance and the org's
    # monthly spend limit); used while under 3 h old, read only (no network). Plus, as
    # the fallback, one ESTIMATE source (labelled "≈"): ``"label=admin_api[:<dotenv
    # path>]"`` — the org's Admin API cost_report, key ANTHROPIC_ADMIN_API_KEY from that
    # file or the env, fetched out-of-band at most every 30 min and cached — or
    # ``"label=runs_jsonl:<path>"`` — the cost_usd sum of a local run ledger (this
    # machine only). Empty (the default) ⇒ no spend read, no network call.
    "claude_api_credit_spend": [],
    # Which account a NEW job (no explicit -A / account select) bills to: "" = default
    # account, a label = pin, "auto" = saturate-earliest-reset routing (see routing.py).
    "job_account": "",
    # The card render gates (t1..t4 / to / ta). False does NOT remove a card: it
    # collapses it to its titled top border, which is where its own chord is named.
    "usage_card_private": True,  # expand the Claude (private) usage card
    "usage_card_work": True,  # expand the Claude (work) usage card
    "usage_card_codex": True,  # expand the Codex usage card
    "usage_card_codex_private": True,  # expand the SECOND Codex card (codex_home_private)
    # Labels of the ``codex_homes_extra`` cards that start COLLAPSED. Inverted relative to
    # the booleans above (which are True = expanded) because the extra cards are dynamic:
    # an unlisted label is expanded, so a newly added login needs no second key.
    "usage_card_codex_extra_collapsed": [],
    # Usage cards the TUI does not draw at all (not even their title line), by card name
    # (claude_private, claude_work, codex, codex_private, codex_<label>, copilot,
    # nixos_supervised, nixos_tier_a) or by chord (t1…t8). Their fetches are unaffected.
    "usage_cards_hidden": ["copilot"],
    # A Codex card whose seat is somebody else's this ``codex_seat_rota`` week collapses
    # by itself, whatever its own gate above says — the seat is BLOCKED for every Codex
    # consumer, so its bars are a week of noise. The gates above are left untouched, so
    # the card comes back to YOUR preference the Monday the seat is ours again; the
    # card's own chord still opens it for the current view. False = render rota weeks
    # exactly like any other.
    "usage_card_codex_rota_collapse": True,
    "usage_card_copilot": True,  # EXPAND the Copilot card (copilot_usage gates the FETCH)
    # External homelab "overseer" alert-triage daemon (a SEPARATE project — unrelated to
    # ccc's own future-job plumbing). Its incidents feed two read-only TUI cards. Empty
    # (the default) = feature OFF: the cards render a placeholder and touch no disk. Point
    # it at the overseer's root dir; the DB is read at <dir>/state/overseer.sqlite (ro).
    "nixos_overseer_dir": "",
    "card_nixos_overseer_supervised": True,  # expand the "nixos overseer supervised" card
    "card_nixos_overseer_tier_a": False,  # expand the "nixos overseer tier_a" card (off by default)
    # `ccc headless -j` (tp#1431): the API-key wrapper's live-marker directory
    # (<pid>.json {caller, item, pid, started, tp}). An optional external dependency, read
    # only: a missing directory just gives every headless run `apikey: null`.
    "claude_apikey_live_dir": "~/.local/state/claude-apikey/live",
    "prune_headless": True,  # daemon deletes contentless leftover rows (headless `claude -p` junk)
    "sync_tab_titles": True,  # daemon keeps every live tab's iTerm title in sync with its badge
    "daemon_interval_sec": 300,  # launchd StartInterval for `ccc daemon`
    "resume_halted": False,  # auto-resume session-limit-halted sessions on reset (INERT: off)
    # Rate-limit FAILOVER: a session halted by "You've hit your … limit" relaunches itself
    # on another configured account (same tab, conversation kept) instead of waiting for the
    # reset. Trigger: the StopFailure hook; backstop: the daemon pass. See limitswitch.py.
    "auto_switch_on_limit": False,  # (INERT: off)
    # Trust policy for that AUTOMATIC relaunch. "require" = the target account must ALREADY
    # trust the cwd (read-only check, nothing written); "ensure" = write the trust flag the
    # way the human-invoked paths do. Anything else (typo, empty, missing) resolves to
    # "require": automation must never widen what a seat may execute on its own.
    "auto_switch_trust": "require",
    # Allowed automatic transitions, "from>to" per entry (labels from claude_accounts).
    # Empty = every configured pair, which for a two-account setup is private <-> work.
    # Quota availability is not billing authorization: a third account added later must not
    # become an automatic target by accident.
    "auto_switch_targets": [],
    # The prompt the relaunched session submits itself ("" = land idle at the composer).
    "auto_switch_prompt": "continue",
    # Cap on SUCCESSFUL automatic switches per session per day (refusals do not count —
    # they carry their own reason-specific backoff).
    "auto_switch_max_per_day": 4,
    # `ccc continue-session accept` (tp#1300): commands run, argv-only (no shell), when the
    # successor accepts a handoff; every one must exit 0 with a JSON object on stdout or the
    # transfer stays `opened`. Placeholders {old} {new} {label} {transfer}. [] = none.
    "handoff_hooks": [],
    # tp#1805: one hook run's budget in seconds (process group killed past it); clamped to
    # 10..480 so accept stays under the 600 s Bash cap the successor's preamble asks for.
    "accept_hook_timeout_sec": 180,
    # tp#1521/tp#1805: `accept` retries a hook that exits non-zero (e.g. tp refusing while the
    # source is between two `start` runs) or times out (a loaded machine) within ONE window
    # of this many seconds, with a doubling wait (10, 20, 40 s) and at most 4 attempts, each
    # run bounded by what remains. 0 = one attempt; clamped to 0..480.
    "accept_hook_retry_sec": 420,
    # tp#1681 L18: the successor's SessionStart hook runs `accept` itself on its single
    # inbound prepared/opened transfer (one attempt, bounded by 45 s). Acts only on a
    # transfer a `continue-session start` created, so it is ON; false = the model runs
    # `accept` from its preamble, as before (the rollback).
    "handoff_auto_accept": True,
    # tp#3484: `continue-session start` refuses when the source's inbound lineage already
    # holds this many relays (earlier successors in one chain) within
    # `relay_burst_window_min` minutes: a facts-only successor re-ran its source's relay
    # instruction six times. A guard that fails closed: only the integer 0 turns it off;
    # anything else out of 0..100 falls back to 3. `start -X -s SID -B` overrides once.
    "relay_burst_max": 3,
    # tp#3484: the burst window in minutes (1..1440; anything else falls back to 30).
    "relay_burst_window_min": 30,
    # `ccc continue-session collect|start` (tp#1479): fact PROVIDERS, a list of tables
    # {argv = [...], timeout_s = N, optional = bool, name = "..."}; placeholders {session}
    # {cwd} {transcript} {config_dir} {phase} {tp_ids}. Each prints a typed-record JSON
    # document (see handoff_facts.py). [] = ccc's own facts only (inert).
    "handoff_facts": [],
    # tp#2372 F3b: the shared SQLite file (tp's store) that holds ccc's thread lifecycle
    # rows (``ccc_threads`` / ``ccc_sessions`` / ``ccc_thread_successions``). "" = off: no
    # shared file is opened or written, ccc's own ``state.db`` thread column stays the
    # source. ccc never creates the file (its owner migrates it).
    "shared_store_path": "",
    # The idle-toggle overlay (`ti` / `ccc toggle-idle`, see idlenotify.py): a writable JSON
    # file that a launcher passes to new sessions as `--settings`. "" = off: the toggle
    # writes the accounts' settings.json as before. Set it when settings.json is declared
    # read-only (a config manager builds it); ccc then never writes settings.json.
    "idle_overlay_path": "",
    "resume_stagger_sec": 120,  # min seconds between resumes across different repos (anti-herd)
    "resume_poll_sec": 30,  # resume-halted watcher poll interval
    "resume_max_attempts": 3,  # give up auto-resuming a session after this many failed tries
    "resume_launch_timeout_sec": 900,  # launched resume idle this long with no progress => retry
    "resume_continue_script": "",  # claude-session-continue.py path ("" = auto-resolve)
    # The script that says whether automation may start a session (cold_gate.py). "" =
    # hooks/cold-gate.py in the Claude home. Missing or failing: deliveries are HELD.
    "cold_gate_script": "",
    # The command a held delivery names to start a cold session by hand; {session} is its id.
    # "" = `ccc resume {session}`.
    "cold_gate_start_line": "",
    # Reading calls that another program answers (passon.py): its full path and that of the
    # list with one form per line. "" or an empty list = ccc answers everything itself.
    "pass_on_program": "",
    "pass_on_list": "",
    # A program that is shown each answer of `ccc quota` afterwards (quota_compare.py). "" = off.
    "quota_compare_program": "",
    "nag_every_n_turns": 1,  # remind to set an AIM every Nth prompt (1=every, 0=never)
    "nudge_unchecked_every_n_turns": 4,  # remind agent to tick finished sub-goals (0 = never)
    "file_lock_enabled": True,  # serialize same-file edits across sessions (PreToolUse lock)
    "file_lock_ttl_sec": 1800,  # a held lock past this with no edit is stale -> reclaimable
    "file_lock_wait_sec": 0,  # >0: PreToolUse polls a held lock this long before denying (0 = deny)
    # The Stop-time lock lease. Claude Code runs the hooks of one event in PARALLEL, so
    # when a turn ends a foreign auto-commit hook may still be committing its files for a
    # minute or more; the Stop hook therefore leases the session's locks instead of
    # dropping them (store.protect_locks) and the lease expires on its own.
    "stop_barrier_enabled": True,  # hold file locks past the turn until the Stop chain can finish
    "stop_barrier_wait_sec": 180,  # how long that lease protects them (clamped to 0..900)
    "stop_barrier_settle_sec": 2,  # settle between drain scans before a close-now/switch-now kill
    # `ccc send` / `ccc answer` refuse with `user_active` while the target tab is the focused
    # tab of the frontmost iTerm2 window and a key was pressed within this many seconds
    # (clamped to 0..600; 0 = no typing guard). Read-only probes; nothing is ever focused.
    "bridge_typing_guard_sec": 30,
    # `ccc send` reads the target's input box (one read-only iTerm screen read) and refuses
    # with `input_not_empty` when it already holds text (tp#1844). A safety guard, so on by
    # default; false skips the read (the rollback switch).
    "bridge_input_guard": True,
    # On a Ghostty tab (no iTerm screen read) that input-box guard needs a draft read:
    # Ghostty's `write_screen_file:copy,vt`, which puts the dump's path on the clipboard
    # for one AppleScript statement (the clipboard is saved and written back). Off = no
    # draft read, so `ccc send` refuses every Ghostty session (`input_not_ready`).
    "bridge_draft_read": False,
    "split_ratio": 0.6,  # TUI: left (table) fraction of the width, 0..1
    "tab_title": "!!!",  # iTerm tab title set when ccc starts ("" = leave alone)
    "tab_color": "red",  # iTerm tab color when ccc starts (name or #rrggbb; "" = none)
    "done_max_age_days": 3,  # hide done sessions older than this many days (0 = show all)
    "future_files": False,  # mirror each FUTURE job (draft) as an Obsidian md file (INERT: off)
    "vault_root": "~/obsidian",  # Obsidian vault root; sessions.future_file is relative to it
    "future_dir": "~/obsidian/01-llm/ccc-tasks/future",  # root of the future-job files
    "delete_dir": "~/obsidian/01-llm/ccc-tasks/delete",  # trash for deleted jobs (restorable)
    "future_pad": "~/obsidian/01-llm/ccc-tasks/new-prompt.md",  # persistent manual capture pad
    # The capture pad alone (INERT: off): register + launch from ``future_pad`` without the
    # per-job FUTURE files (``future_files``). Either switch keeps the sync watcher.
    "future_pad_enabled": False,
    "future_delete_grace_sec": 600,  # missing job file grace before its draft is archived
    # The credential scrubber (the session handoff, ``ccc await`` and the launch check use
    # it). First token = the scrubber executable, resolved through the external-deps
    # registry ($SECRET_BROKER_CLIENT → $PATH; a token containing "/" is used verbatim and
    # must exist + be executable); the rest are its arguments. The document goes in on
    # stdin, the VOUCHED document comes back on stdout; exit 0 = vouched, anything else =
    # refused. "" = no scrubber — fail closed. (The key keeps its historical ``mirror_``
    # name: the vault mirrors it was first written for are gone, tp#2266.)
    "mirror_scrub_cmd": "secret-broker-client.py scrub --shapes",
    # Launch credential check: before a FUTURE draft is launched from its ``launch: true``
    # toggle, run the scrubber's ``check`` verb (``mirror_scrub_cmd``) over its AIM + prompt
    # and refuse the launch on a leak or a degraded checker (INERT: off).
    "launch_secret_check": False,
    "vault_name": "",  # Obsidian vault name for obsidian:// URIs ("" = basename of vault_root)
    # Root of the category/repo tree (layout <repo_root>/<category>/<repo>). Resolution:
    # this value → the env fallback of repos.repo_root → "" (no tree: every session falls
    # into the "others" bucket).
    "repo_root": "",
    # Optional category → colour (name or #rrggbb) overrides for the session list. Empty means
    # colours come from the tab-colour cache, with a deterministic hashed-palette fallback.
    "category_colors": {},
    # Shell template to scaffold a new repo, with {category} and {name} placeholders (run via
    # the shell). "" hides/disables the TUI "create new repo" affordance.
    "create_repo_command": "",
    # "<host>/<owner>" that create_repo_command creates repos under. Read only on a host whose
    # repos moved to a code root (repo_resolver.py): a new repo's checkout is
    # <code_root>/<host>/<owner>/<name>. "" there = the TUI refuses to create one.
    "new_repo_owner": "",
    # launchd agent label prefix (macOS). The periodic daemon agent uses this label; the
    # WatchPaths future-sync agent derives "<prefix>.ccc-future-sync" (the label minus its
    # last dot-segment), like the quota-probe agent.
    "launchd_label": "com.claude-command-center",
    # launchd labels another manager owns (e.g. a Home Manager module): `ccc daemon
    # --install/--uninstall` skip them and `ccc install-update-window` refuses them.
    "launchd_external_labels": [],
    # Persistent tmux session hosting launcher="tmux" windows (resume/start-job).
    "tmux_session": "ccc",
    # Local night window ("HH:MM-HH:MM", may wrap midnight) in which `ccc update-window`
    # parks every session when a restart-required macOS update is pending (tp#3247).
    "update_window": "01:00-06:00",
    # The session list groups strictly by this category order (see repo_root); within a
    # category, AIM-defined sessions sort first, then by progress.
    "folder_order": ["home", "infra", "llms", "sdsc"],
    # `ccc restore-snapshot`: which programs a non-Claude pane may RE-RUN from its
    # captured argv. A pane whose argv[0] basename is listed here is relaunched with the
    # exact argv `ccc snapshot` read out of the kernel (re-quoted per element); anything
    # else restores as a plain shell at the pane's cwd that merely PRINTS what used to
    # run there. Nothing here runs without an explicit `ccc restore-snapshot`, so this is
    # not an inert-defaults key — it only narrows what that command may relaunch.
    "snapshot_restore_commands": [
        "vi",
        "vim",
        "nvim",
        "less",
        "man",
        "tail",
        "htop",
        "btop",
        "top",
        "ccc",
        "ssh",
    ],
}

# Removed knobs are accepted in existing files but have no effect. Keeping this
# explicit allow-list prevents config writers from treating a safe old key as an unknown
# key that blocks an otherwise unrelated update; the next save simply omits it.
DEPRECATED_LLM_CONFIG_KEYS = frozenset(
    {
        "llm_model",
        "score_model",
        "score_backends",
        "score_custom_command",
        "gemini_model",
        "assess_aim_model",
        "drift_model",
        "short_aim_backend",
        "short_aim_model",
        "llm_account",
        "sharpen_every_n_turns",  # the agent-side sharpen nudge is gone (tp#1566)
        "session_names",  # ccc generates no session names any more (tp#1808)
        # The vault session mirrors are gone (tp#2266): their switches, roots and the
        # unscrubbed opt-out still load from an old config.toml and are omitted on save.
        "mirror_running",
        "mirror_done",
        "mirror_sessions",
        "running_dir",
        "done_dir",
        "sessions_dir",
        "mirror_allow_unscrubbed",
    }
)


# Fresh-install INERT contract: every key below defaults to False so a bare `ccc`
# install spends NO LLM tokens, spawns NO external tools (gh / codex / claude -p /
# resume watcher), auto-closes NOTHING, and writes ONLY under CLAUDE_HOME until the
# user opts in via `ccc init`. `ccc init` will present these as its consent checklist
# (the LLM-token checkers — score/grade/assess/drift/summarize/autoprogress/short-aim —
# recommended ON). Keep this list and the DEFAULTS above in lockstep: each member MUST
# be False in DEFAULTS (a test enforces both the membership and the values).
# The members come grouped the way `ccc init` asks for consent (:mod:`wizard` re-exports
# these tuples as its consent groups — ONE list, no second spelling of the keys).
#: The editable FUTURE-job files: offered only when a vault path is supplied.
INERT_FUTURE_KEYS: tuple[str, ...] = (
    "future_files",  # no vault writes (FUTURE-job markdown mirror)
    "future_pad_enabled",  # no capture-pad reads/writes (the one inbound vault file)
)
#: The launch credential check: offered only when a credential scrubber resolves.
INERT_LAUNCH_CHECK_KEYS: tuple[str, ...] = (
    "launch_secret_check",  # no scrubber `check` spawn before a toggle launch
)
#: Offered individually, each behind its own dependency / caveat.
INERT_OFFERED_KEYS: tuple[str, ...] = (
    "copilot_usage",  # no `gh` billing calls
    "resume_halted",  # no resume watcher / continue-script spawns
    "reap",  # never auto-close a stranger's sessions un-asked
)
#: The cheap LLM progress checkers, offered as ONE recommended-ON toggle.
INERT_CHECKER_KEYS: tuple[str, ...] = (
    "aim_score_on_set",  # no LLM AIM-score refine
    "grade_on_turn",  # no after-turn progress grader spawn
    "assess_aim_on_turn",  # no AIM-met self-assessment spawn
    "drift_check",  # no impartial drift-checker spawn
    "summarize",  # no summary / next-step LLM regeneration
    "autoprogress",  # no sub-goal auto-derive / auto-check LLM passes
    "short_aim",  # no codex/claude short-label generation
)
#: Deliberately NOT asked by `ccc init` (why: :data:`wizard.UNMAPPED_INERT`).
INERT_UNASKED_KEYS: tuple[str, ...] = (
    "verify_subgoals_llm",  # no per-sub-goal LLM verification (already off; kept for the contract)
    "claude_usage",  # no keychain read / Claude OAuth /usage fetch
    "codex_usage",  # no Codex auth.json read / chatgpt.com usage fetch
    "agy_usage",  # no `agy` process spawn / Antigravity quota fetch
    "auto_switch_on_limit",  # no automatic account failover on a rate-limit halt
    "handoff_hooks",  # no command runs on a continue-session accept ([] = falsy)
    "handoff_facts",  # no fact provider runs on a continue-session collect/start ([] = falsy)
    "peer_name_from_aim",  # no running Claude session is renamed (hook sessionTitle)
    "shared_store_path",  # no shared thread store is opened or written ("" = falsy)
    "idle_overlay_path",  # the idle toggle writes settings.json as before ("" = falsy)
    "auto_close_parked",  # no parked/handed-off session is marked done/archived by pattern
    "codex_debate_incremental",  # no plan is debated in parts (whole-plan debates only)
)
INERT_DEFAULT_KEYS: tuple[str, ...] = (
    INERT_FUTURE_KEYS
    + INERT_LAUNCH_CHECK_KEYS
    + INERT_OFFERED_KEYS
    + INERT_CHECKER_KEYS
    + INERT_UNASKED_KEYS
)


def ccc_home() -> Path:
    """Root of ccc's OWN state (``$CCC_HOME`` if set, else :func:`claude_home`).

    Deliberately distinct from :func:`claude_home`: a *work* Claude process that
    exports ``CLAUDE_HOME`` in its environment must not be able to split ccc's SQLite
    DB / config across two directories. ccc's state is anchored here instead. Defaults
    to ``claude_home()`` so today's behaviour (DB under ``~/.claude/command-center``)
    is unchanged when ``CCC_HOME`` is unset.
    """
    env = os.environ.get("CCC_HOME")
    return Path(env) if env else claude_home()


def codex_home() -> Path:
    """Root of OpenAI Codex CLI's state (``~/.codex`` unless ``CODEX_HOME`` is set)."""
    env = os.environ.get("CODEX_HOME")
    return Path(env) if env else Path.home() / ".codex"


def codex_home_private() -> Path | None:
    """The optional SECOND ``CODEX_HOME`` (a different ChatGPT login), or ``None``.

    Configured as ``codex_home_private`` (e.g. ``"~/.codex-private"``, created by
    ``CODEX_HOME=~/.codex-private codex login``). Empty — the default — means the
    feature is off: no second card is drawn at all, exactly like the Claude work card
    on a machine with no ``work`` account.
    """
    raw = load_config().codex_home_private.strip()
    return Path(raw).expanduser() if raw else None


# The labels the two built-in Codex homes own. A ``codex_homes_extra`` entry may not
# re-use one: it would silently shadow the seat every other module names by that label.
RESERVED_CODEX_LABELS = ("default", "private")


def codex_homes_extra() -> dict[str, Path]:
    """Label → ``CODEX_HOME`` for every THIRD-and-further ChatGPT login, in config order.

    Parses the ``codex_homes_extra`` config key — a ``list[str]`` of ``"label=path"``
    entries. Empty (the default) ⇒ ``{}``: only the two built-in homes exist, which is
    today's behaviour.
    """
    return parse_codex_homes_extra(load_config().codex_homes_extra)


def parse_codex_homes_extra(entries: list[str]) -> dict[str, Path]:
    """Pure ``"label=path"`` parser behind :func:`codex_homes_extra`.

    Split out so callers holding an already-loaded ``Config`` (the TUI's render tick)
    can resolve the extra homes without re-reading the config file. Mirrors
    :func:`parse_claude_accounts`'s tolerance — an entry with no ``=``, a blank path, a
    label failing ``_ACCOUNT_LABEL_RE``, or a label in :data:`RESERVED_CODEX_LABELS` is
    SKIPPED without crashing, and a repeated label keeps its FIRST entry. The path is
    ``expanduser()``-ed but deliberately NOT ``resolve()``-d, exactly like
    :func:`codex_home_private` (``quota._canonical_codex_homes`` resolves where it needs
    identity).
    """
    homes: dict[str, Path] = {}
    for entry in entries:
        label, sep, raw = entry.partition("=")
        if not sep:
            continue  # no "=" → not a "label=path" entry
        label, raw = label.strip(), raw.strip()
        if not raw or not _ACCOUNT_LABEL_RE.match(label):
            continue  # blank path or a label that could smuggle a path separator
        if label in RESERVED_CODEX_LABELS or label in homes:
            continue  # never shadow a built-in seat; a duplicate keeps the first entry
        homes[label] = Path(raw).expanduser()
    return homes


def codex_seat_order() -> list[str]:
    """The configured Codex seat order, raw — stripped, deduped, strings only.

    The labels of :func:`command_center.quota._canonical_codex_homes` in the order every
    Codex consumer should TRY them (``["private", "de", "default"]``). Empty — the
    default — means the canonical order (``default`` -> ``private`` -> extras).

    Deliberately unvalidated here: ``quota.resolve_seat_order`` decides which of these
    labels exist on this machine (and reports the rest as ``unknown``), so a login that
    is temporarily unconfigured never turns the whole order into a hard error.
    """
    seen: list[str] = []
    for raw in load_config().codex_seat_order:
        label = str(raw).strip()
        if label and label not in seen:
            seen.append(label)
    return seen


# ``codex_seat_policy`` is read on every seat ranking (several times per run); a
# misspelled value must be reported, but not once per call.
_SEAT_POLICY_WARNED = False
CODEX_SEAT_POLICIES = ("fill", "order")


def codex_seat_policy() -> str:
    """How the Codex seats are RANKED: ``"fill"`` (the default) or ``"order"``.

    ``fill`` spends the seat whose weekly allowance resets soonest — the closer a seat
    is to its reset, the more of its unused allowance is about to be thrown away.
    ``order`` is the strict 2026-09-04 behaviour, kept as the escape hatch.

    An unrecognised value degrades to ``fill`` with ONE stderr note rather than raising:
    a typo in a config key must not take every Codex consumer on the machine offline.
    """
    global _SEAT_POLICY_WARNED  # pylint: disable=global-statement
    raw = str(load_config().codex_seat_policy or "").strip().lower()
    if raw in CODEX_SEAT_POLICIES:
        return raw
    if not _SEAT_POLICY_WARNED:
        _SEAT_POLICY_WARNED = True
        print(
            f"⚠️  codex_seat_policy={raw!r} is not fill|order — using fill",
            file=sys.stderr,
        )
    return "fill"


def codex_seat_rota() -> list[str]:
    """The configured seat-rota entries, raw — stripped, deduped, strings only.

    One ``"label=YYYY-MM-DD@IANA_ZONE:name,name[,…]"`` per SHARED seat. Deliberately
    unvalidated here, exactly like :func:`codex_seat_order`:
    :func:`command_center.seat_rota.parse_codex_seat_rota` owns the grammar and REPORTS
    every problem, and :mod:`command_center.quota` turns a problem naming a configured
    seat into a blocked row. Raising here would take every Codex consumer on the machine
    offline over one typo.
    """
    seen: list[str] = []
    for raw in load_config().codex_seat_rota:
        entry = str(raw).strip()
        if entry and entry not in seen:
            seen.append(entry)
    return seen


def codex_seat_rota_me() -> str:
    """WHICH rota name this machine's operator is (``""`` when unset).

    Never normalized beyond stripping: a name that does not match the rota's own spelling
    must fail CLOSED (the seat blocks) rather than be quietly lower-cased into somebody
    else's week.
    """
    return str(load_config().codex_seat_rota_me or "").strip()


class DebatePolicyError(ValueError):
    """The ``codex_debate_*`` policy cannot be trusted — the message names the key."""


@dataclass(frozen=True)
class DebateSeatPolicy:
    """The validated debate start-cap policy (tp#619): see the ``codex_debate_*`` DEFAULTS.

    ``seats`` holds resolved seat LABELS (aliases already mapped) in PREFERENCE order
    (tp#2672 B2: every registered seat may bill a debate; the listed ones are tried
    first) and is EMPTY when the routing order alone decides. ``seat_caps`` maps a label
    to its own ``(strict, default)`` caps.
    """

    seats: tuple[str, ...]
    cap_strict: float
    cap_default: float
    seat_caps: dict[str, tuple[float, float]]
    big_repos: tuple[str, ...]
    pause_pct: float = 90.0  # the configured mid-debate pause point (tp#620)
    five_hour_reserve_pct: float = 30.0  # 5h percent a START must leave
    weekly_floor_pct: float = 3.0  # weekly percent a start / continue needs left
    incremental: bool = False  # debate in parts when the whole plan does not fit (tp#2992)
    part_boxes: int = 5  # boxes per incremental part, 1..50
    part_brief_kib: int = CODEX_DEBATE_PART_BRIEF_KIB_DEFAULT  # KiB per assembled part brief, 2..64

    def cap_for(self, label: str, tier: str) -> float:
        """The cap *label* is judged by in *tier* (``strict`` | ``default``)."""
        strict, default = self.seat_caps.get(label, (self.cap_strict, self.cap_default))
        return strict if tier == "strict" else default

    def is_big_repo(self, repo: str) -> bool:
        """True when *repo* (``category/repo`` or a bare name) is listed as big.

        A full entry matches a full repo exactly; when either side is a bare name the
        bare names are compared, so ``tp`` matches ``home/tp`` but ``sdsc/tp`` does not.
        """
        wanted = repo.strip().strip("/")
        if not wanted:
            return False
        for entry in self.big_repos:
            if "/" in entry and "/" in wanted:
                if entry == wanted:
                    return True
            elif entry.rsplit("/", 1)[-1] == wanted.rsplit("/", 1)[-1]:
                return True
        return False


def _debate_cap(key: str, raw: object) -> float:
    """One cap value, 1..100, or a :class:`DebatePolicyError` naming *key*."""
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        raise DebatePolicyError(f"{key}: {raw!r} is not a number")
    try:
        value = float(raw)
    except ValueError as exc:
        raise DebatePolicyError(f"{key}: {raw!r} is not a number") from exc
    if not 1 <= value <= 100:
        raise DebatePolicyError(f"{key}: {value:g} is outside 1..100")
    return value


def _debate_share(key: str, raw: object) -> float:
    """One reserve / floor value, 0..100, or a :class:`DebatePolicyError` naming *key*."""
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        raise DebatePolicyError(f"{key}: {raw!r} is not a number")
    try:
        value = float(raw)
    except ValueError as exc:
        raise DebatePolicyError(f"{key}: {raw!r} is not a number") from exc
    if not 0 <= value <= 100:
        raise DebatePolicyError(f"{key}: {value:g} is outside 0..100")
    return value


def _debate_flag(key: str, raw: object) -> bool:
    """One on/off switch — a real boolean only, or a :class:`DebatePolicyError`."""
    if not isinstance(raw, bool):
        raise DebatePolicyError(f"{key}: {raw!r} is not true/false")
    return raw


def _debate_int(key: str, raw: object, low: int, high: int) -> int:
    """One whole number in ``low..high``, or a :class:`DebatePolicyError` naming *key*."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise DebatePolicyError(f"{key}: {raw!r} is not a whole number")
    if not low <= raw <= high:
        raise DebatePolicyError(f"{key}: {raw} is outside {low}..{high}")
    return raw


def _debate_str_list(key: str, raw: object) -> list[str]:
    """A list of non-empty strings, stripped, or a :class:`DebatePolicyError`."""
    if not isinstance(raw, list):
        raise DebatePolicyError(f"{key}: expected a list, got {type(raw).__name__}")
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise DebatePolicyError(f"{key}: entry {entry!r} is not a non-empty string")
        out.append(entry.strip())
    return out


def codex_debate_policy(cfg: Config | None = None) -> DebateSeatPolicy:  # pylint: disable=too-many-locals
    """The debate start-cap policy, validated as ONE object — fail closed on any doubt.

    Raises :class:`DebatePolicyError` (message names the offending key) for a
    config.toml that EXISTS but does not parse (the general loader falls back to pure
    defaults there; this policy does not), a non-list, a malformed ``label=s/d`` entry, a
    cap outside 1..100, or a seat label (after ``codex_seat_aliases``) that is not a
    registered Codex seat. ``codex_debate_pause_pct`` (tp#620) is validated here too, and
    so are ``codex_debate_five_hour_reserve_pct`` / ``codex_debate_weekly_floor_pct`` (0..100)
    and the incremental keys (tp#2992): ``codex_debate_incremental`` (a real boolean),
    ``codex_debate_part_boxes`` (whole number 1..50), ``codex_debate_part_brief_kib`` (2..64).

    ``codex_debate_seats`` is a preference ORDER over all seats (tp#2672 B2), never an
    allowlist: which seat may run is the live eligibility verdict's call
    (:func:`command_center.quota.codex_seat_eligibility`), not this list's.
    """
    cfg = load_config() if cfg is None else cfg
    if not cfg.loaded_from_disk:
        raise DebatePolicyError(f"config.toml does not parse ({config_path()})")
    registered = set(codex_homes())
    aliases: dict[str, str] = {}
    for entry in cfg.codex_seat_aliases:
        alias, sep, label = str(entry).partition("=")
        if sep and alias.strip() and label.strip():
            aliases.setdefault(alias.strip().lower(), label.strip())

    def _label(key: str, token: str) -> str:
        label = token if token in registered else aliases.get(token.lower(), token)
        if label not in registered:
            raise DebatePolicyError(f"{key}: {token!r} is not a registered Codex seat")
        return label

    seats: list[str] = []
    for token in _debate_str_list("codex_debate_seats", cfg.codex_debate_seats):
        label = _label("codex_debate_seats", token)
        if label not in seats:
            seats.append(label)
    seat_caps: dict[str, tuple[float, float]] = {}
    key = "codex_debate_seat_caps"
    for entry in _debate_str_list(key, cfg.codex_debate_seat_caps):
        token, sep, caps = entry.partition("=")
        strict, slash, default = caps.partition("/")
        if not sep or not slash or not token.strip():
            raise DebatePolicyError(f"{key}: {entry!r} is not 'label=<strict>/<default>'")
        seat_caps[_label(key, token.strip())] = (
            _debate_cap(key, strict.strip()),
            _debate_cap(key, default.strip()),
        )
    return DebateSeatPolicy(
        seats=tuple(seats),
        cap_strict=_debate_cap("codex_debate_cap_strict_pct", cfg.codex_debate_cap_strict_pct),
        cap_default=_debate_cap("codex_debate_cap_default_pct", cfg.codex_debate_cap_default_pct),
        seat_caps=seat_caps,
        big_repos=tuple(
            entry.strip("/")
            for entry in _debate_str_list("codex_debate_big_repos", cfg.codex_debate_big_repos)
        ),
        pause_pct=_debate_cap("codex_debate_pause_pct", cfg.codex_debate_pause_pct),
        five_hour_reserve_pct=_debate_share(
            "codex_debate_five_hour_reserve_pct", cfg.codex_debate_five_hour_reserve_pct
        ),
        weekly_floor_pct=_debate_share(
            "codex_debate_weekly_floor_pct", cfg.codex_debate_weekly_floor_pct
        ),
        incremental=_debate_flag("codex_debate_incremental", cfg.codex_debate_incremental),
        part_boxes=_debate_int("codex_debate_part_boxes", cfg.codex_debate_part_boxes, 1, 50),
        part_brief_kib=_debate_int(
            "codex_debate_part_brief_kib", cfg.codex_debate_part_brief_kib, 2, 64
        ),
    )


#: The Claude usage windows a relay account switch may be gated on (``relay_switch_windows``).
RELAY_SWITCH_WINDOW_NAMES: tuple[str, ...] = ("five_hour", "seven_day")


class RelaySwitchError(ValueError):
    """The ``relay_switch_*`` settings cannot be trusted — the message names the key."""


def relay_switch_policy(cfg: Config | None = None) -> tuple[float, tuple[str, ...]]:
    """``(threshold_pct, windows)`` for the relay successor's account pick (tp#2149).

    Validated like ``codex_debate_pause_pct``: the percentage must be a number in
    1..100, the windows a non-empty list of :data:`RELAY_SWITCH_WINDOW_NAMES` (deduped,
    order kept). Anything else raises :class:`RelaySwitchError` naming the key.
    """
    cfg = load_config() if cfg is None else cfg
    key = "relay_switch_weekly_pct"
    raw = cfg.relay_switch_weekly_pct
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise RelaySwitchError(f"{key}: {raw!r} is not a number")
    pct = float(raw)
    if not 1 <= pct <= 100:
        raise RelaySwitchError(f"{key}: {pct:g} is outside 1..100")
    key = "relay_switch_windows"
    names = cfg.relay_switch_windows
    if not isinstance(names, list) or not names:
        raise RelaySwitchError(f"{key}: expected a non-empty list, got {names!r}")
    windows: list[str] = []
    for name in names:
        if name not in RELAY_SWITCH_WINDOW_NAMES:
            allowed = ", ".join(RELAY_SWITCH_WINDOW_NAMES)
            raise RelaySwitchError(f"{key}: {name!r} is not one of {allowed}")
        if name not in windows:
            windows.append(name)
    return pct, tuple(windows)


#: Upper bound of ``codex_model_refusal_ttl_h``: a refusal older than 30 days proves nothing.
MODEL_REFUSAL_TTL_MAX_H = 720.0


class RefusalTtlError(ValueError):
    """``codex_model_refusal_ttl_h`` cannot be trusted — the message names the key."""


def codex_model_refusal_ttl_h(cfg: Config | None = None) -> float:
    """Hours a ``refused:model`` attempt blocks its (seat, model) pair (tp#2672 B1).

    A number (never a bool) in ``(0, MODEL_REFUSAL_TTL_MAX_H]``; anything else raises
    :class:`RefusalTtlError` naming the key. The eligibility verdict catches it and uses
    the default, so a typo can neither unblock a refusing pair nor block one forever.
    """
    cfg = load_config() if cfg is None else cfg
    key = "codex_model_refusal_ttl_h"
    raw = cfg.codex_model_refusal_ttl_h
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise RefusalTtlError(f"{key}: {raw!r} is not a number")
    hours = float(raw)
    if not 0 < hours <= MODEL_REFUSAL_TTL_MAX_H:
        raise RefusalTtlError(f"{key}: {hours:g} is outside (0, {MODEL_REFUSAL_TTL_MAX_H:g}]")
    return hours


def unknown_config_keys() -> list[str]:
    """Keys in the on-disk ``config.toml`` that :data:`DEFAULTS` does not know, sorted.

    :func:`save_config` re-emits ONLY ``DEFAULTS`` keys, so any other key in the file —
    a hand-added setting, a typo, a key from a newer ccc — is silently DROPPED by a
    save. A writer that rewrites the config on the user's behalf checks this first and
    refuses rather than deleting something it never read. ``[]`` when the file is
    missing or unparsable (nothing would be lost that is not already lost).
    """
    path = config_path()
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return sorted(
        str(key) for key in data if key not in DEFAULTS and key not in DEPRECATED_LLM_CONFIG_KEYS
    )


def codex_homes() -> dict[str, Path]:
    """Label -> ``CODEX_HOME`` for every configured Codex (ChatGPT) login.

    Always ``{"default": codex_home()}``, plus ``{"private": …}`` when
    ``codex_home_private`` is set, then one entry per ``codex_homes_extra`` login in
    config order. The labels name the account in ``ccc codex-usage -a LABEL`` output and
    key the per-home live usage caches: ``default`` and ``private`` are FIXED strings,
    while the extra labels are whatever ``codex_homes_extra`` spells them.
    """
    homes = {"default": codex_home()}
    private = codex_home_private()
    if private is not None:
        homes["private"] = private
    homes.update(codex_homes_extra())
    return homes


def claude_config_dirs() -> dict[str, Path]:
    """Map each configured Claude account label → its resolved config directory.

    Parses the ``claude_accounts`` config key — a ``list[str]`` of ``"label=path"``
    entries. Empty (the default) ⇒ ``{"private": claude_home()}`` (today's single
    account). Each path is ``expanduser()``-ed and ``resolve()``-d. A label must match
    ``^[a-z0-9][a-z0-9_-]*$`` (it feeds usage-cache filenames, so it may never carry a
    path separator); any malformed entry — a bad label, a missing ``=``, or an empty
    path — is SKIPPED without crashing. When nothing valid survives, falls back to the
    single-``private`` default.
    """
    return parse_claude_accounts(load_config().claude_accounts)


_LAUNCH_PROFILE_RE = re.compile(r"^[a-z0-9-]{1,32}$")


class LaunchProfileError(ValueError):
    """A launch profile label is unknown, malformed or no longer resolves to an executable."""


def valid_launch_profile_label(label: str) -> bool:
    """Whether *label* has the ``[a-z0-9-]{1,32}`` shape of a launch-profile label."""
    return bool(_LAUNCH_PROFILE_RE.match(label))


def parse_launch_profiles(entries: object) -> dict[str, str]:
    """Pure ``"label=executable"`` parser behind :func:`resolve_launch_profile`.

    Malformed entries are skipped (never raised): a label outside ``[a-z0-9-]{1,32}``, a
    missing ``=``, an executable that is empty, holds whitespace (more than one token,
    i.e. arguments or a shell line) or any control character.
    """
    profiles: dict[str, str] = {}
    if not isinstance(entries, list):
        return profiles
    for entry in entries:
        if not isinstance(entry, str):
            continue
        label, sep, exe = entry.partition("=")
        label, exe = label.strip(), exe.strip()
        if not sep or not valid_launch_profile_label(label) or not exe:
            continue
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in exe):
            continue
        profiles[label] = exe
    return profiles


def resolve_launch_profile(label: str, cfg: Config | None = None) -> str:
    """The absolute executable of launch profile *label*, or :class:`LaunchProfileError`.

    Resolved at registration AND at every launch: the configured token must be an
    existing executable file (an absolute or ``~`` path) or a name found on ``PATH``.
    """
    label = (label or "").strip()
    if not valid_launch_profile_label(label):
        raise LaunchProfileError(f"launch profile {label!r} is not a valid label")
    exe = parse_launch_profiles((cfg or load_config()).claude_launch_profiles).get(label)
    if exe is None:
        raise LaunchProfileError(
            f"launch profile {label!r} is not configured (claude_launch_profiles)"
        )
    expanded = os.path.expanduser(exe)
    found = expanded if os.sep in expanded else shutil.which(expanded)
    if not found or not os.path.isfile(found) or not os.access(found, os.X_OK):
        raise LaunchProfileError(
            f"launch profile {label!r}: executable {exe!r} was not found or is not executable"
        )
    return os.path.abspath(found)


# The only value that turns the automatic relaunch's trust check into a trust WRITE.
_TRUST_ENSURE = "ensure"


def auto_switch_trust_policy(cfg: Config | None = None) -> str:
    """``"ensure"`` only when the config says exactly that; ``"require"`` for everything else.

    The config is raw TOML with no coercion (:func:`load_config` copies values straight
    into :class:`Config`), so a typo, a bool, ``None`` or a missing key must not be able to
    grant an automatic relaunch permission to WRITE ``hasTrustDialogAccepted`` into another
    account's ``.claude.json``. Fail closed: anything that is not the literal string
    ``"ensure"`` (case/space-insensitive) is ``"require"`` — the target account must already
    trust the directory, and the automatic path only ever READS the flag.
    """
    raw = (cfg or load_config()).auto_switch_trust
    ensure = isinstance(raw, str) and raw.strip().lower() == _TRUST_ENSURE
    return _TRUST_ENSURE if ensure else "require"


def parse_auto_switch_targets(entries: object) -> set[tuple[str, str]]:
    """Parse ``auto_switch_targets`` (``["work>private", …]``) into ``{(from, to)}``.

    Mirrors :func:`parse_claude_accounts`'s tolerance: a malformed entry is skipped, never
    raised on. An empty result means "no explicit allow-list" — see
    :func:`auto_switch_allowed`, which then falls back to every configured pair.
    """
    out: set[tuple[str, str]] = set()
    if not isinstance(entries, list):
        return out
    for entry in entries:
        if not isinstance(entry, str) or ">" not in entry:
            continue
        source, _, target = entry.partition(">")
        source, target = source.strip(), target.strip()
        if source and target and source != target:
            out.add((source, target))
    return out


def auto_switch_allowed(source: str, target: str, cfg: Config | None = None) -> bool:
    """True when an automatic ``source -> target`` account failover is authorized.

    Quota availability is not a billing authorization: a third account added to
    ``claude_accounts`` must not silently become an automatic target. With an explicit
    ``auto_switch_targets`` allow-list only its pairs are permitted; with none, every
    CONFIGURED pair is (for the two-account setup this feature was built for that is exactly
    private <-> work). Both labels must still be configured accounts.
    """
    if not source or not target or source == target:
        return False
    labels = set(claude_config_dirs())
    if source not in labels or target not in labels:
        return False
    allowed = parse_auto_switch_targets((cfg or load_config()).auto_switch_targets)
    return (source, target) in allowed if allowed else True


def claude_account_email_map() -> dict[str, str]:
    """Map each Claude account label → its hard-linked expected email (see DEFAULTS).

    Parses the ``claude_account_emails`` config key. Empty ⇒ ``{}`` (no hard link
    configured — deliberately NO ``{"private": ...}`` fallback the way
    :func:`claude_config_dirs` has one: an absent hard link means "resolve by path
    only", not "assume private").
    """
    return parse_claude_account_emails(load_config().claude_account_emails)


def claude_disabled_accounts() -> set[str]:
    """The account labels listed in ``claude_accounts_disabled`` (see DEFAULTS)."""
    return parse_claude_accounts_disabled(load_config().claude_accounts_disabled)


def parse_claude_accounts_disabled(entries: object) -> set[str]:
    """Pure parser behind :func:`claude_disabled_accounts`: valid labels only, never raises."""
    if not isinstance(entries, list):
        return set()
    return {e.strip() for e in entries if isinstance(e, str) and _ACCOUNT_LABEL_RE.match(e.strip())}


def parse_claude_account_emails(entries: list[str]) -> dict[str, str]:
    """Pure ``"label=email"`` parser behind :func:`claude_account_email_map`.

    Mirrors :func:`parse_claude_accounts`'s tolerance: an entry with no ``=``, a
    label failing ``_ACCOUNT_LABEL_RE``, or a value with no ``@`` is SKIPPED without
    crashing. Unlike ``claude_accounts`` there is no non-empty fallback — an empty
    result means "no hard link configured" for every label.
    """
    emails: dict[str, str] = {}
    for entry in entries:
        label, sep, raw = entry.partition("=")
        if not sep:
            continue  # no "=" → not a "label=email" entry
        label, raw = label.strip(), raw.strip()
        if not raw or "@" not in raw or not _ACCOUNT_LABEL_RE.match(label):
            continue  # blank/malformed email, or a label that could smuggle a path separator
        emails[label] = raw
    return emails


# The four FIXED usage cards a subscription-end date can be pinned to. These are CARD
# keys, not account labels: the two Claude cards are keyed by the account label they
# render (see SUBSCRIPTION_CARD_ACCOUNTS), the two Codex ones by which CODEX_HOME they
# read. A ``codex_<label>`` key is accepted on top of these four — one per
# ``codex_homes_extra`` card, whose labels are only known at runtime (see
# :func:`is_subscription_card`).
SUBSCRIPTION_CARDS = ("claude_private", "claude_work", "codex", "codex_private")
# The Claude subscription cards → the account label whose OAuth profile carries their
# billing anniversary. The two Codex cards have no entry: their date comes from a
# CODEX_HOME's id_token, not from an account label.
SUBSCRIPTION_CARD_ACCOUNTS = {"claude_private": "private", "claude_work": "work"}
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def subscription_end_map() -> dict[str, str]:
    """Map each usage card → its configured subscription end (``"YYYY-MM-DD"``/``"auto"``).

    Parses the ``subscription_ends`` config key. Empty ⇒ ``{}``: no card advertises a
    renewal date, which is also the fresh-install default (an ``auto`` entry is what
    authorizes the extra profile fetch, so an unconfigured install makes no such call).
    """
    return parse_subscription_ends(load_config().subscription_ends)


def is_subscription_card(card: str) -> bool:
    """True for a card key a subscription-end date may be pinned to.

    The four fixed :data:`SUBSCRIPTION_CARDS`, plus ``codex_<label>`` for any extra
    Codex card — its label comes from ``codex_homes_extra``, so it cannot be enumerated
    here; the same ``_ACCOUNT_LABEL_RE`` that gates the label there gates it here, which
    keeps a typo (``codex_De``, ``codex_``) rejected exactly as before.
    """
    if card in SUBSCRIPTION_CARDS:
        return True
    if not card.startswith("codex_"):
        return False
    return _ACCOUNT_LABEL_RE.match(card[len("codex_") :]) is not None


def parse_subscription_ends(entries: list[str]) -> dict[str, str]:
    """Pure ``"card=YYYY-MM-DD"`` / ``"card=auto"`` parser behind :func:`subscription_end_map`.

    Mirrors :func:`parse_claude_account_emails`'s tolerance — an entry with no ``=``, a
    card :func:`is_subscription_card` rejects, or a value that is neither ``auto`` nor a
    REAL ISO-8601 date (``2026-02-30`` is rejected, not just mis-shaped strings) is
    SKIPPED without crashing, so one typo in the config never blanks the other cards.
    """
    ends: dict[str, str] = {}
    for entry in entries:
        card, sep, raw = entry.partition("=")
        if not sep:
            continue  # no "=" → not a "card=value" entry
        card, raw = card.strip(), raw.strip()
        if not is_subscription_card(card):
            continue
        if raw == "auto":
            ends[card] = raw
            continue
        if not _ISO_DATE_RE.match(raw):
            continue
        try:
            datetime.date.fromisoformat(raw)
        except ValueError:
            continue  # well-shaped but not a real day (2026-02-30)
        ends[card] = raw
    return ends


def guard_vault_path(path: Path) -> Path:
    """Fail loudly when a TEST resolves a vault path under the real ``$HOME``.

    The future/running/done roots default to the user's actual Obsidian vault.
    Under pytest every resolved root must live in a tmp dir (the autouse
    ``_isolate_vault_dirs`` conftest fixture rewrites loaded configs) — a test
    that still reaches a ``$HOME`` path would silently export fixture sessions
    into the real vault, so raise instead. No-op outside pytest.
    """
    if "PYTEST_CURRENT_TEST" in os.environ:
        expanded = path.expanduser()
        if expanded.is_relative_to(Path.home()):
            raise RuntimeError(
                f"test-isolation breach: vault path {expanded} resolves under $HOME; "
                "point the config's vault dirs at a tmp_path (see tests/conftest.py)"
            )
    return path


def app_home() -> Path:
    """This tool's state directory (``$CCC_HOME/command-center``)."""
    return ccc_home() / "command-center"


def db_path() -> Path:
    """Path to the SQLite store."""
    return app_home() / "state.db"


def config_path() -> Path:
    """Path to the optional user config TOML."""
    return app_home() / "config.toml"


@dataclass
class Config:
    """User-tunable settings (see ``DEFAULTS`` for meanings)."""

    idle_timeout_min: int = 60
    kill_closes_tab: bool = False
    launcher: str = "iterm"
    term_open_cmd: str = "term-open"
    launch_effort: str = "xhigh"
    stale_days: int = 7
    deadline_warn_days: int = 2
    llm_custom_command: str = ""
    notify: list[str] = field(default_factory=lambda: ["auto"])
    statusline_enabled: bool = True
    reap: bool = False
    auto_close_parked: bool = False  # done+archive matching PARKED rows (tp#2978)
    auto_close_parked_patterns: list[str] = field(
        default_factory=lambda: list(AUTO_CLOSE_PARKED_PATTERNS)
    )
    summarize: bool = False
    max_summaries_per_run: int = 3
    autoprogress: bool = False
    max_autoprogress_per_run: int = 3
    grade_on_turn: bool = False
    grade_debounce_sec: int = 30
    assess_aim_on_turn: bool = False
    max_aim_assess_per_run: int = 3
    aim_history: bool = True
    aim_intercept: bool = True
    aim_intercept_block: bool = True
    switch_intercept: bool = True
    aim_on_main_line: bool = False
    aim_in_tab_title: bool = False
    aim_in_window_title: bool = False
    peer_name_from_aim: bool = False
    aim_score: bool = True
    aim_score_threshold: int = 50
    aim_score_on_set: bool = False
    verify_subgoals_llm: bool = False
    adapt_subgoals_on_aim_change: bool = True
    drift_check: bool = False
    aim_column: str = "first"  # /aim column revision: "first" (revision (1)) | "latest"
    short_aim: bool = False
    usage_refresh_sec: float = 5.0
    copilot_usage: bool = False
    copilot_usage_refresh_sec: int = 900
    copilot_usage_refresh_active_sec: int = 300
    copilot_model: str = "gpt-6.1-terra"
    copilot_card_title: str = "Copilot"
    # Fallback only: the seat's real AI-Credit entitlement is read live from
    # `/copilot_internal/user` (usage._fetch_copilot_quota) and wins whenever it answers.
    # This guess is used solely when that endpoint is unreachable; 1,900 is the
    # documented Copilot Business per-user baseline.
    copilot_credit_quota: int = 1900
    agy_usage: bool = False  # run `agy -p /usage` to meter the Antigravity account (INERT: off)
    agy_usage_refresh_sec: int = 900
    agy_usage_refresh_active_sec: int = 300
    # What a full OpenCode Zen top-up is worth, in USD — the denominator of the wallet
    # bar. 0 = no bar: the `opencode-priv` row then reports spend as text, because a
    # figure with no denominator cannot prove headroom. The BALANCE itself is not here;
    # it is a measurement you record with `ccc quota -C`. See DEFAULTS.
    opencode_credit_usd: float = 0.0
    opencode_usage_refresh_sec: int = 900
    opencode_free_model: str = "deepseek-v4.1-flash-free"
    opencode_probe_timeout_sec: int = 150
    opencode_probe_ttl_sec: int = 3600
    # What Muse Code spend is measured against, in USD — the `budget` bar's denominator
    # and the local-policy block line. 0 = no bar. See DEFAULTS.
    muse_budget_usd: float = 20.0
    muse_usage_refresh_sec: int = 900
    claude_usage: bool = False  # fetch the Claude /usage OAuth endpoint (INERT: off)
    claude_usage_refresh_sec: int = 600
    claude_usage_refresh_active_sec: int = 200
    codex_usage: bool = False  # fetch the live chatgpt.com Codex usage endpoint (INERT: off)
    codex_usage_refresh_sec: int = 600
    codex_usage_refresh_active_sec: int = 200
    codex_home_private: str = ""  # second CODEX_HOME ("" = no second Codex card)
    codex_homes_extra: list[str] = field(default_factory=list)  # "label=path" per extra login
    codex_seat_order: list[str] = field(default_factory=list)  # seat labels, "" = canonical order
    codex_seat_policy: str = "fill"  # "fill" (resets-soonest first) | "order" (strict)
    # "label=YYYY-MM-DD@IANA_ZONE:name,name[,…]" per SHARED seat + this machine's operator
    codex_seat_rota: list[str] = field(default_factory=list)
    codex_seat_rota_me: str = ""
    codex_seat_aliases: list[str] = field(default_factory=list)  # "alias=label" for /switch
    # Debate start caps (tp#619) — validated together by codex_debate_policy().
    codex_debate_seats: list[str] = field(default_factory=list)  # preference order; [] = routing
    codex_debate_cap_strict_pct: float = 70
    codex_debate_cap_default_pct: float = 75
    codex_debate_seat_caps: list[str] = field(default_factory=list)  # "label=strict/default"
    codex_debate_big_repos: list[str] = field(default_factory=list)  # force the strict tier
    codex_debate_pause_pct: float = 90  # mid-debate pause point (tp#620)
    codex_debate_five_hour_reserve_pct: float = 30  # 5h percent a debate START leaves
    codex_debate_weekly_floor_pct: float = 3  # weekly percent a debate needs (to measure)
    codex_debate_incremental: bool = False  # debate in parts near the limit (INERT: off)
    codex_debate_part_boxes: int = 5  # boxes per incremental part, 1..50
    codex_debate_part_brief_kib: int = (
        CODEX_DEBATE_PART_BRIEF_KIB_DEFAULT  # KiB per assembled part brief, 2..64
    )
    codex_model_refusal_ttl_h: float = 24  # (seat, model) refusal block, hours (tp#2672)
    relay_switch_weekly_pct: int = 98  # relay account switch threshold (tp#2149)
    relay_switch_windows: list[str] = field(default_factory=lambda: ["seven_day"])
    claude_accounts: list[str] = field(default_factory=list)  # "label=path" per Claude account
    claude_account_emails: list[str] = field(default_factory=list)  # "label=email" hard link
    claude_accounts_disabled: list[str] = field(default_factory=list)  # labels given up
    claude_launch_profiles: list[str] = field(default_factory=list)  # "label=executable"
    subscription_ends: list[str] = field(default_factory=list)  # "card=YYYY-MM-DD|auto"
    # "label=usd:N,day:D[,from:YYYY-MM-DD]" per Claude account (API credit grant)
    claude_api_credits: list[str] = field(default_factory=list)
    # "label=admin_api[:dotenv]" | "label=runs_jsonl:path" (spend source for the estimate)
    claude_api_credit_spend: list[str] = field(default_factory=list)
    job_account: str = ""  # "" = default account, a label = pin, "auto" = burn-rate routing
    usage_card_private: bool = True
    usage_card_work: bool = True
    usage_card_codex: bool = True
    usage_card_codex_private: bool = True  # render gate for the second Codex card
    # Labels of the codex_homes_extra cards that are COLLAPSED (unlisted = expanded).
    usage_card_codex_extra_collapsed: list[str] = field(default_factory=list)
    usage_cards_hidden: list[str] = field(default_factory=lambda: ["copilot"])
    # Collapse a Codex card for the week its seat belongs to somebody else (no config
    # write: the card's own gate is left alone and takes over again when the week flips).
    usage_card_codex_rota_collapse: bool = True
    usage_card_copilot: bool = True  # render gate (copilot_usage stays the fetch gate)
    nixos_overseer_dir: str = ""  # external overseer root ("" = feature off)
    card_nixos_overseer_supervised: bool = True
    card_nixos_overseer_tier_a: bool = False
    claude_apikey_live_dir: str = "~/.local/state/claude-apikey/live"  # ccc headless markers
    prune_headless: bool = True
    sync_tab_titles: bool = True
    daemon_interval_sec: int = 300
    resume_halted: bool = False
    auto_switch_on_limit: bool = False
    auto_switch_trust: str = "require"
    auto_switch_targets: list[str] = field(default_factory=list)
    auto_switch_prompt: str = "continue"
    auto_switch_max_per_day: int = 4
    handoff_hooks: list[list[str]] = field(default_factory=list)  # continue-session accept
    accept_hook_timeout_sec: int = 180  # one accept hook run's budget (10..480)
    accept_hook_retry_sec: int = 420  # accept's hook retry window (0 = off, ≤ 480)
    handoff_auto_accept: bool = True  # the first handoff prompt runs accept (UserPromptSubmit)
    relay_burst_max: int = 3  # tp#3484: lineage relays that refuse the next (0 = off)
    relay_burst_window_min: int = 30  # tp#3484: the burst window (1..1440 min)
    handoff_facts: list[dict[str, object]] = field(default_factory=list)  # fact providers
    shared_store_path: str = ""  # tp#2372 F3b: the shared thread store ("" = off)
    idle_overlay_path: str = ""  # the idle toggle's overlay file ("" = off: settings.json)
    resume_stagger_sec: int = 120
    resume_poll_sec: int = 30
    resume_max_attempts: int = 3
    resume_launch_timeout_sec: int = 900
    resume_continue_script: str = ""
    cold_gate_script: str = ""  # may automation start a session? ("" = default path)
    cold_gate_start_line: str = ""  # start a cold session by hand ("" = ccc resume {session})
    pass_on_program: str = ""  # answers the calls on the list ("" = off); see passon.py
    pass_on_list: str = ""  # the list's path ("" = off)
    quota_compare_program: str = ""  # is shown the answers of `ccc quota`; see quota_compare.py
    nag_every_n_turns: int = 1
    nudge_unchecked_every_n_turns: int = 4
    file_lock_enabled: bool = True
    file_lock_ttl_sec: int = 1800
    file_lock_wait_sec: int = 0
    stop_barrier_enabled: bool = True
    stop_barrier_wait_sec: int = 180
    stop_barrier_settle_sec: int = 2
    bridge_typing_guard_sec: int = 30
    bridge_input_guard: bool = True
    bridge_draft_read: bool = False
    split_ratio: float = 0.6
    tab_title: str = "!!!"
    tab_color: str = "red"
    done_max_age_days: int = 3
    future_files: bool = False
    vault_root: str = "~/obsidian"
    future_dir: str = "~/obsidian/01-llm/ccc-tasks/future"
    delete_dir: str = "~/obsidian/01-llm/ccc-tasks/delete"
    future_pad: str = "~/obsidian/01-llm/ccc-tasks/new-prompt.md"
    future_pad_enabled: bool = False
    future_delete_grace_sec: int = 600
    mirror_scrub_cmd: str = "secret-broker-client.py scrub --shapes"
    launch_secret_check: bool = False
    vault_name: str = ""
    repo_root: str = ""
    category_colors: dict[str, str] = field(default_factory=dict)
    create_repo_command: str = ""
    new_repo_owner: str = ""
    launchd_label: str = "com.claude-command-center"
    launchd_external_labels: list[str] = field(default_factory=list)  # skipped by installers
    tmux_session: str = "ccc"
    update_window: str = "01:00-06:00"
    folder_order: list[str] = field(default_factory=lambda: ["home", "infra", "llms", "sdsc"])
    # Programs `ccc restore-snapshot` may re-run from a captured pane's exact argv.
    snapshot_restore_commands: list[str] = field(
        default_factory=lambda: [
            "vi",
            "vim",
            "nvim",
            "less",
            "man",
            "tail",
            "htop",
            "btop",
            "top",
            "ccc",
            "ssh",
        ]
    )
    # Fail-closed sentinel — DELIBERATELY absent from ``DEFAULTS`` so it is never
    # serialized (``save_config`` iterates ``DEFAULTS`` keys). ``load_config`` sets it
    # False when an EXISTING config.toml failed to read/parse and we fell back to pure
    # defaults; ``save_config`` then refuses to overwrite that file (see both docstrings).
    loaded_from_disk: bool = True


# One-entry memo for :func:`load_config`, keyed on the config file's identity
# ``(path, st_mtime_ns, st_size)``. See the load_config docstring for the contract.
_CONFIG_MEMO: tuple[tuple[str, int, int], Config] | None = None


def _config_key(path: Path) -> tuple[str, int, int]:
    """Identity of the config file: ``(path, mtime_ns, size)``, ``-1``/``-1`` when missing.

    A missing file is a real, cacheable state (a fresh install runs on pure DEFAULTS),
    and the sentinel differs from every stat of a real file, so the memo drops itself the
    moment the file appears.
    """
    try:
        stat = path.stat()
    except OSError:
        return (str(path), -1, -1)
    return (str(path), stat.st_mtime_ns, stat.st_size)


def invalidate_config_cache() -> None:
    """Drop the :func:`load_config` memo — call after writing ``config.toml``.

    ``st_mtime_ns`` has real granularity, so a save landing within the same tick as the
    previous load would otherwise re-serve the pre-save Config. :func:`save_config` calls
    this itself; a test (or any other writer that bypasses ``save_config``) must too.
    """
    global _CONFIG_MEMO  # pylint: disable=global-statement
    _CONFIG_MEMO = None


def _clamped_int(value: int, low: int, high: int, fallback: int) -> int:
    """*value* coerced to an int inside ``low..high``; *fallback* when it is not a number.

    A hand-edited config.toml can put anything in a numeric key (tomllib happily yields a
    string or a list), and :func:`load_config` must never raise: every caller of it is a
    hot path, and one that did raise would take the hooks, the TUI and the daemon with it.
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def _burst_int(value: object, low: int, high: int, default: int) -> int:
    """*value* when it is a real ``int`` (never a ``bool``) inside ``low..high``, else
    *default* (tp#3484). A safety guard fails closed: a bool, a float (``inf`` too), a
    string or an out-of-range number never turns the relay burst guard off; never raises.
    """
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return value
    return default


def launch_secret_check_armed(cfg: Config) -> bool:
    """Whether the launch credential check runs (the ONE arming formula, tp#2266).

    Armed by the dedicated ``launch_secret_check`` key alone (the vault-mirror arming
    term left with the mirrors). The launch tripwire (``futuresync._credential_tripwire``),
    ``ccc doctor``'s "launch secret check" line and its "launch check → scrubber" row all
    read this, so they can never disagree.
    """
    return bool(cfg.launch_secret_check)


def vault_features_on(cfg: Config) -> bool:
    """Whether any vault surface is on: the job files or the capture pad alone.

    The systemd watcher units and the doctor's vault section read this one formula
    (tp#2266: ``future_pad_enabled`` alone keeps the pad's trigger).
    """
    return bool(cfg.future_files or cfg.future_pad_enabled)


def hold_lease(cfg: Config, now: int) -> int:
    """The retry time of a HELD attached prompt: one daemon pass ahead (tp#1867 Q4).

    ``daemon_interval_sec - 60`` so launchd jitter and the strict ``fire_at <= now`` test
    never skip the next pass; never under 60 s. Read by the daemon's attached delivery and
    the park panel's park-now path.
    """
    return now + max(60, int(cfg.daemon_interval_sec) - 60)


def load_config() -> Config:
    """Load config from TOML, layered over ``DEFAULTS`` (memoized on the file's identity).

    Fail-closed guard against the "failed load → save defaults" clobber that once
    silently wiped a real config: when an EXISTING config.toml cannot be read or parsed
    (OSError / ``tomllib.TOMLDecodeError``) we still return the DEFAULTS-populated Config
    as before, but flag it ``loaded_from_disk=False``. :func:`save_config` refuses to
    persist such a Config over the existing file. A MISSING file (fresh install) keeps
    ``loaded_from_disk=True`` — saving defaults there is expected and safe.

    **Why the memo:** this is a hot path, not a startup-only read. Painting one TUI/``ccc
    ls`` frame of 629 rows re-entered it 629 times (``tabsymbol.cell_for`` →
    ``symbol_for_repo`` → ``colors.short_folder`` → ``repos.repo_root``), re-parsing the
    same TOML every time — 5.2 s of pure parsing under load. The memo is keyed on
    ``(path, st_mtime_ns, st_size)``, so an edit by any process (or by ``ccc`` itself) is
    picked up on the next call without a watcher; ``st_size`` catches the rare same-tick
    rewrite that keeps the mtime.

    **Deep-copy contract:** every call returns a Config the caller OWNS. The TUI's
    toggles mutate ``self.cfg`` in place and the test suite rewrites vault paths on the
    loaded object, so handing out the cached instance would poison every later reader.

    A failed parse is NEVER cached (``loaded_from_disk=False``): a repaired file must
    take effect on the very next call, whatever its stat says.
    """
    global _CONFIG_MEMO  # pylint: disable=global-statement
    path = config_path()
    memo_key = _config_key(path)
    memo = _CONFIG_MEMO
    if memo is not None and memo[0] == memo_key:
        return copy.deepcopy(memo[1])
    data: dict[str, object] = dict(DEFAULTS)
    loaded_from_disk = True
    if path.exists():
        try:
            with path.open("rb") as handle:
                data.update(tomllib.load(handle))
        except (OSError, tomllib.TOMLDecodeError):
            loaded_from_disk = False
    cfg = Config(**{key: data[key] for key in DEFAULTS if key in data})  # type: ignore[arg-type]
    cfg.loaded_from_disk = loaded_from_disk
    # Range-checked settings. The Stop lease bounds how long a peer can be refused a
    # file after its holder's turn ended, so a hand-edited 10_000 would strand a contended
    # file for hours. Clamped SILENTLY — this runs in the PreToolUse/Stop hot path, where a
    # printed warning would land in a hook's stdout (a Claude Code protocol channel).
    cfg.stop_barrier_wait_sec = _clamped_int(cfg.stop_barrier_wait_sec, 0, 900, 180)
    cfg.bridge_typing_guard_sec = _clamped_int(cfg.bridge_typing_guard_sec, 0, 600, 30)
    # A safety guard fails closed: only an explicit boolean false turns it off.
    cfg.bridge_input_guard = cfg.bridge_input_guard is not False
    # The draft read touches the clipboard: only an explicit boolean true turns it on.
    cfg.bridge_draft_read = cfg.bridge_draft_read is True
    cfg.accept_hook_timeout_sec = _clamped_int(cfg.accept_hook_timeout_sec, 10, 480, 180)
    cfg.accept_hook_retry_sec = _clamped_int(cfg.accept_hook_retry_sec, 0, 480, 420)
    # tp#3484: only the explicit integer 0 turns the relay burst guard off.
    cfg.relay_burst_max = _burst_int(cfg.relay_burst_max, 0, 100, 3)
    cfg.relay_burst_window_min = _burst_int(cfg.relay_burst_window_min, 1, 1440, 30)
    if loaded_from_disk:
        _CONFIG_MEMO = (memo_key, copy.deepcopy(cfg))
    return cfg


# The escapes TOML requires inside a basic ("…") string, per the spec.
_TOML_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def _toml_str(value: str) -> str:
    """Render *value* as a valid TOML basic string, escaping quotes/backslashes/controls.

    Every string ``save_config`` emits must go through here. Naive ``f'"{value}"'``
    interpolation once bricked a real config: an ``llm_custom_command`` containing an
    inner ``"`` (``... ${CCC_LLM_PURPOSE:+-p "$CCC_LLM_PURPOSE"} ...``) terminated the
    basic string early, so ``tomllib`` raised ``TOMLDecodeError``, ``load_config`` fell
    back to pure DEFAULTS and the whole multi-account feature set silently switched off.
    """
    out: list[str] = []
    for ch in value:
        esc = _TOML_ESCAPES.get(ch)
        if esc is not None:
            out.append(esc)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_list_item(item: object) -> str:
    """Render one list element; a nested list stays a TOML array (never its ``str()`` repr).

    ``handoff_hooks`` is ``list[list[str]]``: ``_toml_str(str(item))`` turned each inner
    list into the string ``"['a', 'b']"``, which ``continue-session accept`` then refused
    (tp#1474).
    """
    if isinstance(item, (list, tuple)):
        return "[" + ", ".join(_toml_list_item(sub) for sub in item) + "]"
    if isinstance(item, dict):  # handoff_facts: a list of inline tables
        pairs = ", ".join(f"{_toml_str(str(k))} = {_toml_list_item(v)}" for k, v in item.items())
        return "{ " + pairs + " }" if pairs else "{}"
    if isinstance(item, bool):
        return str(item).lower()
    if isinstance(item, (int, float)):
        return str(item)
    return _toml_str(str(item))


def save_config(cfg: Config) -> None:  # pylint: disable=too-many-branches
    """Write the config back to the TOML file (flat key = value).

    Fail-closed guard: if config.toml already exists but *cfg* is flagged
    ``loaded_from_disk=False`` (its :func:`load_config` hit an OSError /
    TOMLDecodeError and fell back to pure DEFAULTS), raise ``RuntimeError`` instead of
    overwriting the file with those defaults — the exact path that once wiped a real
    config. The user must fix or delete the unparsable file by hand first.

    The write is atomic and keeps a one-deep backup: before replacing an existing,
    non-empty file whose content differs from the new text, the current bytes are copied
    to ``config.toml.bak`` (same directory); the new text is written to a unique
    ``tempfile.mkstemp`` file in that directory and swapped in with ``os.replace``, so a
    concurrent reader never observes a truncated/empty file. There is no lock —
    concurrent whole-file saves are last-wins; the atomicity only guarantees no partial
    read.

    Every emitted string — scalar, list item, dict key AND dict value — goes through
    :func:`_toml_str`, so a value carrying a quote or backslash stays parsable TOML
    instead of poisoning the file into the fail-closed path above.

    The :func:`load_config` memo is dropped right after the write: the stat key alone
    cannot be trusted here, because a save landing in the same ``st_mtime_ns`` tick as
    the load that preceded it would keep serving the pre-save Config.
    """
    path = config_path()
    if path.exists() and cfg.loaded_from_disk is False:
        raise RuntimeError(
            "refusing to overwrite existing config.toml: it could not be parsed when "
            "loaded; fix it by hand or delete it first"
        )
    app_home().mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for key in DEFAULTS:
        value = getattr(cfg, key)
        if isinstance(value, bool):
            lines.append(f"{key} = {str(value).lower()}")
        elif isinstance(value, int):
            lines.append(f"{key} = {value}")
        elif isinstance(value, float):
            lines.append(f"{key} = {value}")
        elif isinstance(value, list):
            items = ", ".join(_toml_list_item(item) for item in value)
            lines.append(f"{key} = [{items}]")
        elif isinstance(value, dict):
            if value:
                items = ", ".join(
                    f"{_toml_str(str(k))} = {_toml_str(str(v))}" for k, v in value.items()
                )
                lines.append(f"{key} = {{ {items} }}")
            else:
                lines.append(f"{key} = {{}}")
        else:
            lines.append(f"{key} = {_toml_str(str(value))}")
    text = "\n".join(lines) + "\n"

    # One-deep backup: preserve the prior content before an overwrite that changes it.
    current = b""
    if path.exists():
        try:
            current = path.read_bytes()
        except OSError:
            current = b""
        if current and current != text.encode("utf-8"):
            with contextlib.suppress(OSError):
                path.with_name(path.name + ".bak").write_bytes(current)

    # Atomic replace: write to a unique temp in the same dir, then os.replace into place.
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
        replaced = True
    finally:
        # `except OSError` leaked the temp on any other exception; only unlink when the
        # replace did NOT happen, or we would delete the file we just wrote.
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
    invalidate_config_cache()  # mtime granularity: never serve the pre-save Config again
    if current != text.encode("utf-8"):
        # The status line reads config keys (thresholds, accounts): a store-wide change.
        from . import changestamp  # pylint: disable=import-outside-toplevel

        changestamp.bump(changestamp.stamp_dir(path.parent), [changestamp.SCOPE_ALL])


class ConfigKeyError(ValueError):
    """``ccc config set|unset`` refused: an unknown key or a value of the wrong type."""


_BOOL_WORDS = {"true": True, "yes": True, "on": True, "1": True}
_BOOL_FALSE_WORDS = {"false": False, "no": False, "off": False, "0": False}


def parse_config_value(key: str, raw: str) -> object:  # pylint: disable=too-many-return-statements
    """*raw* coerced to the type of ``DEFAULTS[key]``; ``ConfigKeyError`` when it does not fit.

    bool: true/false (yes/no, on/off, 1/0); int/float: a number; str: as given; list: a
    JSON array, or comma-separated strings (empty = ``[]``); dict: a JSON object.
    """
    if key not in DEFAULTS:
        raise ConfigKeyError(f"unknown config key {key!r}")
    default = DEFAULTS[key]
    text = raw.strip()
    try:
        if isinstance(default, bool):
            word = text.lower()
            if word in _BOOL_WORDS:
                return True
            if word in _BOOL_FALSE_WORDS:
                return False
            raise ValueError("expected true or false")
        if isinstance(default, int):
            return int(text)
        if isinstance(default, float):
            return float(text)
        if isinstance(default, str):
            return raw
        if isinstance(default, list):
            if text.startswith("["):
                value = json.loads(text)
                if isinstance(value, list):
                    return value
                raise ValueError("expected a JSON array")
            return [part.strip() for part in text.split(",") if part.strip()]
        value = json.loads(text)
        if isinstance(value, dict):
            return value
        raise ValueError("expected a JSON object")
    except ValueError as exc:
        raise ConfigKeyError(f"bad value for {key} ({type(default).__name__}): {exc}") from exc


def _write_key(key: str, value: object) -> None:
    cfg = load_config()
    setattr(cfg, key, value)
    try:
        save_config(cfg)
    except RuntimeError as exc:  # an unparsable config.toml: never clobbered
        raise ConfigKeyError(str(exc)) from exc


def set_config_key(key: str, raw: str) -> object:
    """Validate *raw* against ``DEFAULTS[key]`` and write it to config.toml (atomic).

    Every ``DEFAULTS`` key is accepted, the inert ones included; an unknown key or a
    value of the wrong type raises :class:`ConfigKeyError` before any write. Returns the
    stored value.
    """
    value = parse_config_value(key, raw)
    _write_key(key, value)
    return value


def unset_config_key(key: str) -> object:
    """Reset *key* to its ``DEFAULTS`` value (the inert default) and write config.toml."""
    if key not in DEFAULTS:
        raise ConfigKeyError(f"unknown config key {key!r}")
    value = copy.deepcopy(DEFAULTS[key])
    _write_key(key, value)
    return value
