#!/usr/bin/env python3
"""Dataclasses, the status enum, and small pure formatting helpers.

Kept dependency-free so the model layer is trivial to unit-test.
"""

# pylint: disable=too-many-lines  # one cohesive model layer: records, enums, every formatting helper
from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum

# The bar helpers live in the stdlib-only `bars` (the lean `ccc aim` path, tp#1758);
# re-exported here so every existing `from .models import progress_bar` keeps working.
from .bars import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    DONE_WORD,
    done_bar_parts,
    effective_progress,
    empty_track_tint,
    progress_bar,
    progress_fraction,
    xterm_rgb,
)

# The live-status rules live in the stdlib-only `livestatus` (the lean `ccc statusline`
# path, tp#1806 B2); re-exported so every `from .models import effective_status` works.
from .livestatus import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    BUSY_RAW_STATUSES,
    derive_status_value,
    effective_status,
)

# The status-line helpers live in the stdlib-only `slrender` (the lean `ccc statusline`
# path, tp#1806); re-exported so every `from .models import loads_todos` keeps working.
from .slrender import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    EFFORT_LEVELS,
    aim_score_pct,
    display_aim,
    drift_unresolved,
    loads_todos,
    low_aim_score,
    todo_box,
    todos_counts,
)

# Session/LiveSession are data records — many fields is the point.
# pylint: disable=too-many-instance-attributes


# NB: `str, Enum` (not `StrEnum`) — the installed mypy types StrEnum members as
# plain `str`, breaking `.value` and `dict[Status, ...]` keys. ruff's UP042 is
# ignored project-wide for this reason (see pyproject.toml).
class Status(str, Enum):
    """Derived session status shown on every card."""

    WORKING = "working"
    WAITING_INPUT = "waiting_input"
    HALTED = "halted"  # blocked by a Claude rate limit ("You've hit your … limit ·")
    WAITING_CODEX = "waiting_codex"  # idle, but Codex quota is exhausted until reset
    IDLE = "idle"
    SNOOZED = "snoozed"  # alive & idle, but a background task it spawned is still running
    PARKED = "parked"
    # Terminal: the work moved to a NEW session (`ccc continue-session`, tp#1300). Not
    # done — the transferred work goes on in the successor (`Session.handed_off_to`).
    HANDED_OFF = "handed_off"
    DONE = "done"
    FAILED = "failed"


STATUS_ICON: dict[Status, str] = {
    Status.WORKING: "▶",
    Status.WAITING_INPUT: "⏸",
    Status.HALTED: "||",  # rate-limit halt — rendered red; distinct from the ⏸ pause
    Status.WAITING_CODEX: "😴",  # Codex quota exhausted; waiting for its reset window
    Status.IDLE: "❯",  # amber prompt chevron — turn done, awaiting YOUR input (not running ▶)
    Status.SNOOZED: "💤",  # background task still running while the session itself is idle
    Status.PARKED: "☾",
    Status.HANDED_OFF: "⇢",
    Status.DONE: "✓",
    Status.FAILED: "✗",
}

# Sort weight for the flat list / kanban ordering: attention first.
STATUS_ORDER: dict[Status, int] = {
    Status.WAITING_INPUT: 0,
    Status.HALTED: 1,  # stuck on a rate limit — surfaces high, just under input-needed
    Status.WAITING_CODEX: 2,  # stuck on Codex quota; lower than Claude halt, above normal work
    Status.WORKING: 3,
    Status.IDLE: 4,
    Status.SNOOZED: 5,  # alive but quietly busy in the background — low attention, below idle
    Status.PARKED: 6,
    Status.HANDED_OFF: 6,  # closed like PARKED; its work lives on in the successor row
    Status.DONE: 7,
    Status.FAILED: 8,
}

# One-line meaning per status. Co-located with STATUS_ICON / STATUS_ORDER so the
# help legend (TUI ``_status_legend``) is generated from code and can never drift:
# the asserts below force every Status to carry an icon, a sort weight AND a help
# line, so adding or removing a status fails import until all three are updated.
STATUS_HELP: dict[Status, str] = {
    Status.WORKING: "live — the agent is busy right now",
    Status.WAITING_INPUT: "live — paused, waiting for your input",
    Status.HALTED: "live — stopped on a Claude rate limit; nothing will revive it",
    Status.WAITING_CODEX: "live — idle, waiting for OpenAI Codex quota reset",
    Status.IDLE: "live — idle, waiting for your input",
    Status.SNOOZED: "live — idle, waiting on a background task to finish",
    Status.PARKED: "closed — process gone; resume with r",
    Status.HANDED_OFF: "handed off — the work continues in a new session (⇢ <its id>)",
    Status.DONE: "AIM marked achieved (done)",
    Status.FAILED: "ended in failure",
}

assert set(STATUS_ICON) == set(Status), "every Status needs a STATUS_ICON entry"
assert set(STATUS_ORDER) == set(Status), "every Status needs a STATUS_ORDER entry"
assert set(STATUS_HELP) == set(Status), "every Status needs a STATUS_HELP entry"

# A HALTED row wears a green ▶ AFTER its red || when ccc will auto-revive it once that
# account's rate limit resets (resume.will_auto_resume: `resume_halted` on, account
# attributable, transcript on disk). So the icon is honest at a glance:
#   ||▶  the limit reset will bring this session back by itself — nothing to do
#   ||   stranded: it will sit here until YOU resume it (r)
# The suffix is per-session, not a static icon, so it never promises a revival that the
# resume watcher would not actually perform.
HALTED_RESUME_ICON = "▶"
HALTED_RESUME_HELP = "live — rate-limit halt; auto-resumes when that account's limit resets"


@dataclass(frozen=True)
class SwitchClaim:
    """The immutable launch snapshot a claimed ``switch-account`` hands to ``switch-now``.

    Read in the same transaction that claims the arm, so the relauncher never falls
    back to defaults for facts the launch depends on (the account pin, the session's
    ``no_codex`` flag, its cwd, whether the user forced past background work, the
    prompt the resumed session submits by itself).
    """

    target: str
    force: bool = False
    no_codex: bool = False
    cwd: str = ""
    prompt: str = ""


@dataclass(frozen=True)
class CloseClaim:
    """A claimed ``mark-done --close`` arm, handed from the Stop hook to ``close-now``.

    ``armed_at`` is the original stamp (a restore never extends the TTL), ``token`` the
    arm's identity (a new arm, an undo or a switch replaces or clears it, so a stale
    ``close-now`` can never restore someone else's decision) and ``bound`` the
    ``"pid:start"`` of the Claude process a RESTORED arm belongs to (``""`` = a fresh arm).
    """

    armed_at: int
    token: str = ""
    bound: str = ""


@dataclass(frozen=True)
class TabbedRow:
    """The few columns of a non-draft row bound to an iTerm tab (``Store.list_tabbed_sessions``).

    Just what the dead-tab release rule needs (tp#1990), so the daemon pass never
    materialises every :class:`Session`.
    """

    session_id: str
    iterm_session_id: str
    last_seen_pid: int | None = None
    status: str = ""
    done: bool = False
    archived: bool = False
    draft: bool = False


@dataclass(frozen=True)
class TermBoundRow:
    """A non-draft row whose terminal registry still binds a tab (tp#3467 B9a): the claude
    incarnation (``term_pid`` + start stamp) and the tab's tty / backend / launcher id
    (``Store.list_term_bound_sessions``)."""

    session_id: str
    term_pid: int
    term_pid_start: str
    term_tty: str
    term_backend: str = ""
    term_id: str = ""
    term_surface: str = ""


@dataclass
class LiveSession:
    """A session currently registered in ``~/.claude/sessions/<pid>.json``."""

    pid: int
    session_id: str
    cwd: str
    kind: str = "interactive"  # interactive | bg | fleet
    entrypoint: str = "cli"  # cli (real user session) | sdk-cli (headless `claude -p`)
    raw_status: str = "idle"  # busy | shell | idle | waiting (see BUSY_RAW_STATUSES)
    name: str | None = None
    agent: str = "claude"
    started_at: int = 0  # epoch ms
    updated_at: int = 0  # epoch ms
    status_updated_at: int = 0  # epoch ms
    alive: bool = False
    # Absolute config dir of the account whose registry this entry came from
    # (stamped by ``ClaudeAdapter.discover``). "" when the id is live in TWO account
    # registries at once — a D9 conflict the adapter refuses to attribute (see
    # ``conflict``), so reconcile must not persist it.
    config_dir: str = ""
    # True when this id was found live in more than one account registry (D9): the
    # adapter leaves ``config_dir`` blank and callers refuse resume/focus until one exits.
    conflict: bool = False
    # True when the registry does not settle ``kind`` and ``raw_status`` by itself: one of the
    # two is not in the file (the default above stands in), or several running processes have
    # this id. ``ccc sessions`` then asks the CLI (``claude_agents.roster_needed``).
    doubtful: bool = False


@dataclass
class SessionEvent:
    """One normalized conversation event of a session transcript.

    Emitted by :meth:`ClaudeAdapter.session_events` (the ONLY place that knows the
    transcript JSONL schema) and consumed by :mod:`command_center.sessionmd` (the
    renderer). ``kind`` is one of:

    * ``"prompt"`` — a human-typed prompt (``text``); same filter as
      ``all_user_prompts``, so prompt events align 1:1 with the prompts tab.
    * ``"text"`` — an assistant text block (``text``).
    * ``"tool"`` — a tool call: ``tool_name`` + raw ``tool_input`` dict, with the
      paired ``tool_result`` text once the transcript's matching result record was
      seen (``None`` while/if unpaired). Thinking blocks are never emitted.
    """

    kind: str  # "prompt" | "text" | "tool"
    text: str = ""  # prompt / assistant text (kind prompt|text)
    tool_name: str = ""  # kind tool
    tool_input: dict = field(default_factory=dict)  # kind tool — raw input payload
    tool_result: str | None = None  # kind tool — paired result text (None = unpaired)


@dataclass
class AimRevision:
    """One entry in a session's AIM history — the progression of its done-condition."""

    aim: str
    score: int  # the AIM's specificity score when it became current (-1 if unknown)
    created_at: int  # epoch ms when this AIM became current (0 = unknown)
    short_aim: str | None = None  # the cheap-model short label for this AIM (None = not generated)
    # Who wrote this revision (``aim_history.set_by``, tp#1566, tp#1991): one of
    # AIM_SET_BY_USER, AIM_SET_BY_LAUNCH, AIM_SET_BY_TOOL, AIM_SET_BY_RELAY; None for a
    # pre-history seed or a row written before every writer stamped (author unknown).
    set_by: str | None = None


#: ``aim_history.set_by`` stamps (tp#1566): the user (``!aim``, ``/aim``, TUI edits,
#: job creation, default ``ccc set-aim``) …
AIM_SET_BY_USER = "user"
#: … the launcher, through ``CLAUDE_SESSION_AIM`` at session start …
AIM_SET_BY_LAUNCH = "launch"
#: … or a tool (``ccc set-aim --by tool`` or under ``AI_AUTOMATED``, an automated job
#: registration, ccc's own generic successor AIM, a cleanup of an unstamped row) …
AIM_SET_BY_TOOL = "tool"
#: … or a handoff that copied an AIM whose first author is unknown (tp#1991): a successor's
#: carried AIM or ``/aim (1)`` anchor when the source row is unstamped. Readers treat it
#: like NULL (author unknown), never like ``user``.
AIM_SET_BY_RELAY = "relay"
#: The stamps ``ccc set-aim -b/--by`` accepts (``launch`` is the hook's own).
AIM_SET_BY_CLI_CHOICES = (AIM_SET_BY_USER, AIM_SET_BY_TOOL)


@dataclass
class FileLock:
    """A cross-session advisory lock a session holds on a file while it edits it."""

    file_path: str  # absolute path — one holder at a time
    session_id: str
    acquired_at: int  # epoch ms when first taken this turn
    refreshed_at: int  # epoch ms of the last edit; the TTL is measured from here
    # Epoch ms until which this lock stays reserved for its holder even after its turn
    # ended (the Stop lease — see Store.protect_locks); 0 = not protected. LAST on
    # purpose, so existing positional construction keeps working.
    protected_until: int = 0


@dataclass
class FileLockWaiter:
    """A session waiting to edit a file another session currently holds."""

    file_path: str
    session_id: str  # the waiting session
    since: int  # epoch ms it started waiting


@dataclass
class Subgoal:
    """One checklist item toward a session's AIM."""

    id: int
    session_id: str
    position: int
    text: str
    checked: bool
    source: str = "user"  # "user" (manual) | "auto" (cheap-model derive) | "agent" (in-session)
    weight: int = 1  # importance multiplier for weighted progress (essential=2, optional=1)
    check_cmd: str | None = None  # optional shell predicate; exit 0 auto-ticks this sub-goal
    model: str | None = None  # model that authored it (auto/agent); None for manual edits
    derived_aim_rev: int = 0  # the AIM revision (1-based) this checklist was built against


@dataclass
class SubgoalRevision:
    """One entry in a session's sub-goal history — how the checklist evolved.

    Mirrors :class:`AimRevision`. ``items`` is the snapshot at this version; the
    drift fields hold the impartial checker's verdict on the change into it.
    """

    items: list[tuple[str, bool]]  # [(text, checked), …] at this version
    aim: str | None  # the AIM the checklist tracked at this version
    aim_rev: int  # the AIM revision (1-based) it was built for
    trigger: str  # auto-derive | user-edit | agent-merge | aim-change
    model: str | None  # model that authored it (None = manual)
    drift_severity: str  # '' | pending | none | low | medium | high
    drift_reason: str | None
    created_at: int  # epoch ms this version became current


@dataclass
class TranscriptScan:
    """Facts scanned from one session's transcript, keyed by the transcript's identity.

    ``(path, mtime_ns, size)`` pin the file state the facts were read from: a later pass
    whose ``stat()`` matches reuses the row without opening the file (frozen transcripts
    of done/parked sessions then cost one stat per pass instead of a full re-parse).
    """

    session_id: str
    path: str
    mtime_ns: int
    size: int
    model: str | None = None  # raw message.model of the last real assistant record
    codex: bool = False  # Codex-workflow marker seen (sticky once True — append-only file)
    codex_scanned_to: int = 0  # byte offset the marker scan has covered
    scanned_at: int = 0  # ms epoch of the scan
    # First record is a queue-operation (a headless ``claude -p`` run); None = not
    # determined yet (empty/unreadable first record), so the next scan re-probes.
    headless: bool | None = None


@dataclass(frozen=True)
class MirrorVouch:
    """One scrubber verdict: the bytes of *path* a scrubber vouched for, and when.

    The mirror pass writes a card only after a scrubber returned it (see
    :mod:`command_center.scrub`); this row is the receipt that lets the NEXT pass skip
    the call. It vouches only while all four identities still hold — the regenerated
    document (``raw_sha``), the bytes on disk (``out_sha``), the exact
    ``mirror_scrub_cmd`` they came from (``policy``) and the row's age — so a changed
    session, an edited file or a new rule set all re-scrub.
    """

    path: str  # absolute mirror path (the primary key)
    session_id: str
    raw_sha: str  # sha256 of the REGENERATED document handed to the scrubber
    out_sha: str  # sha256 of the VOUCHED document written to disk
    policy: str  # the mirror_scrub_cmd string that produced it
    vouched_at: int  # epoch ms (see :func:`now_ms`)
    # sha256 of the card's INPUTS when it was vouched ("" = a legacy row): lets the next
    # pass recognise an unchanged card without rendering it (the retired mirror export).
    src_fp: str = ""


@dataclass(frozen=True)
class MirrorHealth:
    """Counters of the LAST mirror pass — what ``ccc doctor`` reports without a rerun.

    A single row (``id = 1``): every pass that acquired the mirror lock overwrites it.
    ``reason`` carries the first withheld reason (never content), "" when nothing was
    withheld.
    """

    at: int  # epoch ms of the pass
    vouched: int  # cards a scrubber vouched for this pass
    scrubbed: int  # cards the scrubber actually CHANGED
    withheld: int  # writes refused (fail closed)
    deferred: int  # cards skipped by the pass budget (disk kept as-is)
    reason: str = ""  # first withheld reason ("" = healthy)


# Future-job model choices: which Claude model a job's overseer / executor runs on.
# The session runs ON the overseer's model; when the executor differs, the overseer is
# told to delegate implementation to Agent-tool subagents on the executor's model.
# ``opus`` FLOATS: it launches ``claude --model opus``, Claude Code's own alias for the
# newest Opus, so a new Opus release needs no edit here. ``opus-4.8`` stays a pinned version.
LLM_CHOICES: tuple[str, ...] = (
    "opus",
    "opus-4.8",
    "sonnet-5",
    "haiku-4.5",
    "fable-5.2",
)
DEFAULT_LLM = "opus"
# Kept as named CLI constants because the new-job parser imports this public surface. All
# job-creation/edit surfaces now share the same retired-model-free choices and default.
NEW_JOB_LLM_CHOICES: tuple[str, ...] = LLM_CHOICES
NEW_JOB_DEFAULT_LLM = DEFAULT_LLM
# Full model ids for ``claude --model`` (the overseer the session runs on).
# sonnet-5 is natively 1M.
LLM_MODEL_IDS: dict[str, str] = {
    "opus": "opus",  # Claude Code's alias: the newest Opus, whatever its version
    "opus-4.8": "claude-opus-4-8",
    "sonnet-5": "claude-sonnet-5",
    "haiku-4.5": "claude-haiku-4-5-20251001",
    "fable-5.2": "claude-fable-5-2",
}
# The Agent-tool ``model`` enum used in the delegation instruction (executor subagents).
LLM_AGENT_ALIAS: dict[str, str] = {
    "opus": "opus",
    "opus-4.8": "opus",
    "sonnet-5": "sonnet",
    "haiku-4.5": "haiku",
    "fable-5.2": "fable",
}
# These three tables give a KNOWN model its label, launch id and colour; they are the
# offered menu, not a gate: a newer model with no row here still launches under its raw
# id (:func:`is_launchable_llm`, :func:`llm_model_id`, :func:`llm_agent_alias`, tp#2335).
# THE superseded-model table (tp#2032): a retired choice → the current one it launches as.
# Rows written before a retirement remain readable, but a retired value is deliberately
# absent from every executable choice/id/alias map above. Launch resolution maps it to its
# replacement before an argv or delegation prompt is built — a stored job, a relay
# successor inheriting its predecessor's observed model, and a raw transcript id alike.
RETIRED_LLM_REPLACEMENTS: dict[str, str] = {
    "fable-5": DEFAULT_LLM,
    "opus-5": "opus",
    # The pinned 5.5 choice was the default before ``opus`` floated: stored rows carrying
    # it (the old column default) launch on the newest Opus.
    "opus-5.5": "opus",
    "opus-4.8-1m": "opus-4.8",
}

# Historical transcripts may name a retired raw model. Reverse-map those observations for
# display without putting the raw id back into the executable ``LLM_MODEL_IDS`` map.
_RETIRED_MODEL_LABELS: dict[str, str] = {
    "claude-fable-5": "fable-5",
    "claude-opus-5": "opus-5",
    "claude-opus-5-5": "opus-5.5",
    "claude-opus-4-8[1m]": "opus-4.8-1m",
}
# A raw Opus id of generation 5 or newer (``claude-opus-5-6``, a future ``claude-opus-5-7``
# or ``claude-opus-6``): a stored or observed one launches on the floating ``opus`` choice
# (:func:`current_model`), so a relay chain follows the newest Opus without a table row per
# release. Opus 4.x and a bracketed variant (``[1m]``) stay pinned. Display is untouched:
# :func:`model_label` still shows the raw id.
_FLOATING_OPUS_RE = re.compile(r"^claude-opus-(\d+)(?:-\d+)*$")
_FLOATING_OPUS_MIN_MAJOR = 5
# Shorthands whose prefix match is genuinely ambiguous and so must be pinned explicitly.
# Empty while bare ``"opus"`` is itself a choice (the floating newest Opus) and so wins
# outright; an older generation needs its version (``"opus-4"`` → opus-4.8).
LLM_PREFIX_ALIASES: dict[str, str] = {}
# Separator glyph between the overseer and executor model in a draft's models readout.
LLM_ARROW = "▸"


def model_label(model_id: str | None) -> str:
    """Reverse-map a raw ``claude --model`` id to its ccc short choice name.

    Active ids reverse-map via :data:`LLM_MODEL_IDS`; retired transcript ids reverse-map
    through a display-only compatibility table. An id not in either map is returned unchanged — an
    unknown/newer model still surfaces its raw id rather than vanishing. ``None`` or an
    empty id → ``""``. Used to label a session's OBSERVED model (``ccc show``).
    """
    if not model_id:
        return ""
    if model_id in _RETIRED_MODEL_LABELS:
        return _RETIRED_MODEL_LABELS[model_id]
    for choice, raw in LLM_MODEL_IDS.items():
        if raw == model_id:
            return choice
    return model_id


# A raw ``claude --model`` id ccc has no table row for (tp#2335): one plain token, so it is
# always a single argv element and never an option (no leading ``-``) or a transcript
# placeholder such as ``<synthetic>``.
_RAW_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*$")
# The family words a raw id may carry, for the Agent-tool ``model`` enum (delegation line).
_AGENT_FAMILIES: tuple[str, ...] = ("opus", "sonnet", "haiku", "fable")


def is_raw_model_id(value: str | None) -> bool:
    """True when *value* is a model id ccc has no choice for but can still launch (tp#2335).

    A non-empty plain token (:data:`_RAW_MODEL_ID_RE`: no whitespace, no leading ``-``, no
    ``<synthetic>``) that is neither an :data:`LLM_CHOICES` name nor a retired value (a
    :data:`RETIRED_LLM_REPLACEMENTS` choice or its raw transcript id), compared
    case-insensitively. A model released after this table was written passes, whatever its
    name or version, so a relay or a stored job keeps it instead of falling back.
    """
    if not value or not _RAW_MODEL_ID_RE.match(value):
        return False
    lowered = value.lower()
    return (
        lowered not in LLM_CHOICES
        and lowered not in RETIRED_LLM_REPLACEMENTS
        and lowered not in _RETIRED_MODEL_LABELS
    )


def is_launchable_llm(value: str | None) -> bool:
    """True for a current :data:`LLM_CHOICES` member or a raw model id (tp#2335).

    The ONE gate for a stored or observed job model: :data:`LLM_CHOICES` is the offered
    menu, never a filter — a raw id is kept, a retired value maps through
    :data:`RETIRED_LLM_REPLACEMENTS`, and only garbage falls back to :data:`DEFAULT_LLM`.
    """
    return bool(value) and (value in LLM_CHOICES or is_raw_model_id(value))


def retired_replacement(value: str | None) -> str | None:
    """The replacement choice for a retired *value*, in either form, else ``None``.

    The form is a retired ccc choice (``opus-5``) or its raw transcript id
    (``claude-opus-5``); matching is case-insensitive and whitespace-trimmed.
    """
    lowered = (value or "").strip().lower()
    if lowered in RETIRED_LLM_REPLACEMENTS:
        return RETIRED_LLM_REPLACEMENTS[lowered]
    label = _RETIRED_MODEL_LABELS.get(lowered)
    return RETIRED_LLM_REPLACEMENTS.get(label) if label is not None else None


def launchable_llm_or(value: str | None, fallback: str) -> str:
    """*value* when launchable, its replacement when retired, else *fallback* (tp#2335).

    The shared repair of a stored job model (store, vault sync, TUI dialog): a raw id is
    kept as-is, a retired choice maps through :data:`RETIRED_LLM_REPLACEMENTS`, and only
    an empty or non-token value takes *fallback*.
    """
    if value and is_launchable_llm(value):
        return value
    return retired_replacement(value) or fallback


def model_select_options(*held: str) -> list[tuple[str, str]]:
    """``(label, value)`` options for a model dropdown: the choices, then held raw ids.

    *held* are the job's current models; a raw id among them (tp#2335) is appended once,
    so the dropdown can show it and saving it unchanged keeps it.
    """
    values = list(LLM_CHOICES)
    values += [v for v in dict.fromkeys(held) if v not in values and is_raw_model_id(v)]
    return [(value, value) for value in values]


def llm_model_id(value: str) -> str:
    """The ``claude --model`` argument for a launchable job model (tp#2335).

    A ccc choice → its :data:`LLM_MODEL_IDS` id; a raw id → itself, after it passed
    :func:`is_raw_model_id` (one argv element, never an option). Anything else raises
    :class:`ValueError`, so no argv is built from an unchecked value.
    """
    if value in LLM_MODEL_IDS:
        return LLM_MODEL_IDS[value]
    if is_raw_model_id(value):
        return value
    raise ValueError(f"not a launchable model: {value!r}")


def llm_agent_alias(value: str) -> str | None:
    """The Agent-tool ``model`` alias for a job model, or ``None`` (tp#2335).

    A ccc choice → its :data:`LLM_AGENT_ALIAS` entry; a raw id → the first family word it
    contains (``opus``, ``sonnet``, ``haiku``, ``fable``); a raw id naming no known family
    → ``None`` (the caller names the raw id instead of an alias).
    """
    if value in LLM_AGENT_ALIAS:
        return LLM_AGENT_ALIAS[value]
    if not is_raw_model_id(value):
        return None
    lowered = value.lower()
    return next((family for family in _AGENT_FAMILIES if family in lowered), None)


def model_effort_cell(model: str, effort: str) -> str:
    """Compact ``model·effort`` label for the ccc ``model`` column (TUI + ``ccc ls``).

    *model* is a session's OBSERVED model (already a :func:`model_label` result): a known
    :data:`LLM_CHOICES` name is shown as-is; any other (unknown/newer) raw id has a leading
    ``"claude-"`` stripped (``"claude-brand-new-9"`` → ``"brand-new-9"``). *effort* is the
    reasoning level. The two are joined with ``"·"`` when both are present; either alone
    stands on its own; both empty → ``"—"`` (a draft that never ran, or nothing observed yet).
    """
    model_part = model if model in LLM_CHOICES else model.removeprefix("claude-") if model else ""
    parts = [part for part in (model_part, effort) if part]
    return "·".join(parts) if parts else "—"


def expand_llm_choice(value: str) -> str | None:
    """Canonicalize a model choice, accepting a unique prefix.

    ``"op"`` → ``"opus"``, ``"sonnet"`` → ``"sonnet-5"``;
    an exact choice passes through unchanged. When one choice is itself a prefix of the
    others it matches, the shortest wins — the longer variant needs its own longer prefix.
    Shorthands whose
    match set has no such common prefix are pinned in :data:`LLM_PREFIX_ALIASES` (bare
    ``"opus"`` → the current generation) since shortest-wins cannot decide them. Returns
    ``None`` when *value* is empty or genuinely ambiguous/unknown — the caller then
    rejects the edit and keeps the previous value. Matching is case-insensitive and
    whitespace-trimmed.
    """
    needle = value.strip().lower()
    if not needle:
        return None
    if needle in LLM_CHOICES:
        return needle
    # A pinned shorthand, or a retired choice (opus-5.5) → its replacement.
    pinned = LLM_PREFIX_ALIASES.get(needle) or RETIRED_LLM_REPLACEMENTS.get(needle)
    if pinned:
        return pinned
    matches = [choice for choice in LLM_CHOICES if choice.startswith(needle)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        shortest = min(matches, key=len)
        if all(choice.startswith(shortest) for choice in matches):
            return shortest
    return None


def resolve_job_llm(value: str | None) -> tuple[str, bool]:
    """Return a launchable job model and whether a retired value was replaced.

    A raw model id (:func:`is_raw_model_id`, tp#2335) is returned unchanged; corrupt values
    use :data:`DEFAULT_LLM`, as before. A persisted pre-retirement value (``fable-5``,
    ``opus-5``) or retired raw id (``claude-opus-5``) resolves to its
    :data:`RETIRED_LLM_REPLACEMENTS` entry, but reports
    ``True`` so the launch boundary can emit exactly one notice even when both job fields
    contain it.
    """
    stripped = (value or "").strip()
    candidate = stripped.lower()
    replacement = retired_replacement(stripped)
    if replacement is not None:
        return replacement, True
    if candidate in LLM_MODEL_IDS:
        return candidate, False
    if is_raw_model_id(stripped):
        return stripped, False
    return DEFAULT_LLM, False


def current_model(model: str | None) -> str:
    """*model* with a superseded value replaced by its current one, in the same form.

    A retired ccc choice (``"opus-5.5"``) → its replacement choice (``"opus"``); a retired
    raw ``claude --model`` id (``"claude-opus-5-5"``) → the replacement's raw id
    (``"opus"``). Both go through :data:`RETIRED_LLM_REPLACEMENTS`, the one table. A raw
    Opus id of generation 5 or newer (``"claude-opus-5-6"``, an unknown
    ``"claude-opus-5-7"``; :data:`_FLOATING_OPUS_RE`) → the floating ``"opus"``, whose
    choice name and launch id coincide. Anything else (current, Opus 4.x, unknown, ``""``)
    passes through unchanged. Every launch path that re-uses a STORED or OBSERVED model
    (relay successor, job launch, handoff facts) calls this first, so a chain started on a
    superseded model never stays on it.
    """
    value = model or ""
    lowered = value.strip().lower()
    if lowered in RETIRED_LLM_REPLACEMENTS:
        return RETIRED_LLM_REPLACEMENTS[lowered]
    label = _RETIRED_MODEL_LABELS.get(lowered)
    if label is not None and label in RETIRED_LLM_REPLACEMENTS:
        return LLM_MODEL_IDS[RETIRED_LLM_REPLACEMENTS[label]]
    floating = _FLOATING_OPUS_RE.match(lowered)
    if floating is not None and int(floating.group(1)) >= _FLOATING_OPUS_MIN_MAJOR:
        return "opus"
    return value


@dataclass
class Session:
    """A tracked session card (one row in the ``sessions`` table)."""

    session_id: str
    cwd: str = ""
    agent: str = "claude"
    # Absolute config dir of the account this session last ran under (the LAST OBSERVED
    # live account — stamped by discover/reconcile and the in-session hooks, never
    # silently flipped). "" means UNKNOWN: in multi-account mode that REFUSES
    # resume/start rather than defaulting to private (D3/O3/O12). Legacy rows are
    # backfilled to ``claude_home()`` by the store migration, so "" only ever means a
    # freshly-created, not-yet-observed row.
    config_dir: str = ""
    version: str | None = None  # Claude Code version last seen in the transcript (e.g. "2.1.193")
    name: str | None = None
    aim: str | None = None  # "this session is done when: ..."
    short_aim: str | None = (
        None  # cheap-model ≤10-word label for the /aim column (None = use full aim)
    )
    aim_score: int = -1  # AIM specificity 0..100 (-1 = unscored); < threshold => vague/red
    aim_score_reason: str | None = None  # one-line "why", from the LLM refine pass
    aim_prev: str | None = None  # the prior AIM, set on a change; cleared next turn (statusline →)
    aim_changed_at: int = 0  # epoch ms the AIM last changed (0 = never)
    aim_met: bool = False  # impartial "is the AIM fulfilled?" verdict (out-of-band, latest-wins)
    aim_assessed_at: int = 0  # epoch ms of the last self-assessment (drives the new-turn gate)
    aim_met_reason: str | None = None  # one-line "why", from the AIM-met checker
    # Estimated time of done, free text BESIDE the AIM (``ccc set-aim-eta``), and the
    # epoch seconds it was set. Not a second done-condition: nothing AIM-derived reads it.
    aim_eta: str | None = None
    aim_eta_set_at: int | None = None
    status: str = Status.IDLE.value
    done: bool = False
    done_at: int = 0  # epoch ms when marked done (0 = not done / unknown)
    next_step: str | None = None
    next_step_source: str = "auto"  # auto | user
    summary: str | None = None
    blocked_on: str | None = None
    deadline: str | None = None  # ISO-8601 date YYYY-MM-DD
    done_check_cmd: str | None = None  # exit 0 => done
    importance: int = 0  # 0..3 -> "", "!", "!!", "!!!"
    iterm_session_id: str | None = None  # $ITERM_SESSION_ID, to focus the live tab
    # The terminal registry (tp#3467 B6): the claude process the hook last saw (pid + its
    # ``ps`` start stamp = the incarnation), its tty, the terminal hosting it (``iterm`` /
    # ``ghostty`` / ``terminal`` / ``tmux``, "" unknown) and the launcher's ``TERM_OPEN_ID``
    # ("" when the tab was not opened by term-open). Every mutation revalidates against it.
    term_pid: int = 0
    term_pid_start: str = ""
    term_tty: str = ""
    term_backend: str = ""
    term_id: str = ""
    # The surface-generation key of that tab (tp#3467 B8, ``surface.surface_key``): the
    # badge, tab colour and title state of the tab are keyed by it ("" = not known).
    term_surface: str = ""
    prompt_count: int = 0  # user prompts seen (for nag throttling)
    last_response_at: int = 0  # epoch ms
    # Epoch ms reconcile first saw the process gone after being alive (0 = alive, or
    # closed before this field existed — display falls back to last_response_at then).
    # Cleared back to 0 the moment the session is observed live again (resume/reopen).
    closed_at: int = 0
    # Epoch-ms when a close-after-turn was requested (`mark-done --close`); 0 = none.
    # The release-locks Stop hook atomically claims it and spawns the detached closer.
    close_requested_at: int = 0
    # The in-flight close arm's identity (uuid4 hex, "" = none) and, once a transient
    # close-now refusal handed it back, the "pid:start" of the process it is bound to.
    # Written only by the Store close transitions (arm/claim/restore/retire/disarm).
    close_token: str = ""
    close_bound: str = ""
    # Who holds an in-flight close token and since when (tp#1595): epoch-ms of the claim
    # (0 = pending/none, or claimed before this field existed) and the holder's
    # "pid:start" ("" = no process registered yet).
    close_claimed_at: int = 0
    close_holder: str = ""
    # `ccc switch-account`: epoch-ms the relaunch-after-turn was armed (0 = none) and the
    # target account's config dir. Claimed together by the release-locks Stop hook, which
    # spawns the detached relauncher (`ccc switch-now`).
    switch_requested_at: int = 0
    switch_config_dir: str = ""
    switch_force: int = 0  # 1 = `switch-account --force`: skip the background-work veto
    # `switch-account -p/--prompt`: the prompt the relaunched session submits by itself
    # ("" = none, it parks idle). Typed as `claude --resume <id> "<prompt>"`.
    switch_prompt: str = ""
    # --- automatic rate-limit failover (limitswitch.py) ------------------------------
    # The halt this session's failover is about: the transcript record's uuid. It is the
    # IDENTITY that makes a halt handle-once — `is_halted` stays true after the relaunch
    # (it ignores trailing user records) until the first assistant record lands on the new
    # seat, so "still halted" alone would re-fire the switch and mis-attribute the OLD
    # account's limit to the new one.
    limit_switch_halt_id: str = ""
    # claimed -> dispatched -> terminated -> delivered -> started, or failed/refused. Only
    # an EMPTY state (or a different halt id) lets a new claim in; every other value means
    # this halt is already owned, so two workers cannot both relaunch the same tab.
    limit_switch_state: str = ""
    limit_switch_at: int = 0  # epoch-ms the claim was taken (TTL for a dead worker)
    limit_switch_source: str = ""  # config dir that HIT the limit (the halt's account)
    limit_switch_target: str = ""  # config dir it is moving to
    limit_switch_pid: int = 0  # the claude process that halted
    limit_switch_pid_start: str = ""  # its start stamp: a recycled pid is not the same process
    limit_switch_reason: str = ""  # why it refused / how it ended (shown by `ccc switch-on-limit`)
    limit_switch_retry_not_before: int = 0  # reason-specific backoff for a REFUSAL
    limit_switch_day: str = ""  # UTC date of the success counter below
    limit_switch_successes: int = 0  # successful switches that day (refusals never count)
    # In-flight IN-PROCESS Agent-tool subagents (SubagentStart − SubagentStop, floored
    # at 0 and reset on session start/end). > 0 vetoes a `switch-account` relaunch: such
    # a subagent has no child process and may not be in the transcript yet.
    active_subagents: int = 0
    subagent_started_at: int = 0  # epoch ms of the latest SubagentStart (0 = never)
    last_seen_pid: int | None = None
    keep: bool = False  # exempt from the idle reaper
    auto_closed: bool = False
    needs_summary: bool = False
    context_offset: int = 0  # bytes of the transcript consumed by auto-progress
    last_progress_at: int = 0  # epoch ms of the last real grading pass (grade-on-turn debounce)
    subgoals_adaptive: bool = False  # checklist re-derives to track the AIM when it changes
    subgoals_aim_rev: int = 0  # AIM revision (1-based) the current checklist was built for
    # Manual progress-bar override, 0..100 (None = auto: the bar shows the sub-goal ratio).
    # Set from the TUI (`e` form / Enter on the progress column); cleared on mark-done.
    manual_progress: int | None = None
    drift_severity: str = ""  # impartial drift verdict: '' (unchecked) | none | low | medium | high
    drift_reason: str | None = None  # one-line "why", from the drift checker
    drift_at: int = 0  # epoch ms drift was flagged (0 = none)
    drift_ack_at: int = 0  # epoch ms drift was acknowledged/resolved (>= drift_at => cleared)
    todos: str | None = (
        None  # JSON snapshot of the live TodoWrite/Task list, [[status, subject], …]
    )
    todos_updated_at: int = 0  # epoch ms of the last todo snapshot
    draft: bool = False  # a not-yet-started "future job": a saved AIM+prompt, launched on demand
    prompt: str | None = None  # the prompt to send when a draft is launched (defaults to the AIM)
    start_when: str | None = (
        None  # draft: free-text "when I intend to start" (e.g. during holidays)
    )
    # Draft: FIXED start date (ISO YYYY-MM-DD). Unlike the free-text start_when, this is
    # machine-readable: it sinks the job into the SCHEDULED bucket (below FINISHED) and
    # makes `ccc start-job` warn + ask before launching ahead of the date.
    start_date: str | None = None
    # Parked-prompt auto-fire (see park.py): epoch SECONDS the armed draft dispatches at
    # (0 = not armed) and the rate-limit window that produced that timestamp
    # ('five_hour' | 'seven_day'; '' = none — a legacy 'fable_week' is read as
    # 'seven_day' by park.normalize_window). Consumed atomically by
    # Store.claim_draft on launch; not mirrored into the Obsidian job file.
    fire_at: int = 0
    fire_window: str = ""
    # The paste-guard hold of an ATTACHED prompt (``daemon._deliver_attached_prompts``,
    # tp#1867): epoch seconds of the first daemon pass that held it (input box not empty,
    # user typing, box not drawn yet, …) and of its last held notice; 0 = not held.
    # Cleared on delivery, on the new-tab path and when ``ccc park`` re-arms the row.
    prompt_held_since: int = 0
    prompt_held_notice_at: int = 0
    # The full session UUID of another job this one depends on finishing first (NULL/'' =
    # none; a single dependency). Drives the red |--> marker + hoisting (see deps.py) and
    # the launch guard; round-trips through the future-job file.
    depends_on: str | None = None
    # How a future job launches: 'claude' (normal session), 'codex'
    # (/codex-implement-task-and-claude-review, Codex implements via patch, Claude verifies),
    # 'codex-write' (only on old jobs: starts exactly like 'codex').
    job_type: str = "claude"
    # Hard opt-out from every Codex integration for THIS session: when set, ccc exports
    # CCC_NO_CODEX=1 into the launch/resume env, so the session's own hooks never fire a
    # codex-debate / plan-gate round and no work is offloaded to the Codex seat. Mutually
    # exclusive with a 'codex'/'codex-write' job_type (a job that IS codex work cannot ban
    # codex) — refused at the domain boundary and again at launch.
    no_codex: bool = False
    # Opaque label of a configured launch profile (config ``claude_launch_profiles``): the
    # session's interactive claude starts through that profile's executable and the env
    # carries ``CCC_LAUNCH_PROFILE=<label>``. ``None`` = the bare ``claude``. Immutable
    # identity: every launch/resume surface propagates it or refuses (never bare claude).
    launch_profile: str | None = None
    # Quiet start (tp#1681 L7w): `start-job` exports CC_LEAN_START=1, so the SessionStart
    # hooks stay quiet — set on a relay successor and a staff session's job.
    lean_start: bool = False
    # Which models a future job runs on. The session runs ON the overseer's model
    # (`claude --model LLM_MODEL_IDS[llm_overseer]`); when llm_exec differs, the launch
    # prompt tells the overseer to delegate implementation to Agent-tool subagents on the
    # exec model (for example, Opus oversees and Sonnet executes — see cli.cmd_start_job).
    llm_overseer: str = DEFAULT_LLM
    llm_exec: str = DEFAULT_LLM
    # OBSERVED runtime values (distinct from the llm_overseer/llm_exec job config, which are
    # pure DB defaults for a session that was never launched as a ccc job): the model the
    # session actually ran on (reverse-mapped label via model_label) and its --effort
    # reasoning level. Captured by core.reconcile (model always; effort for live sessions,
    # flag-or-settings-default) and cli.cmd_statusline. "" until observed.
    model: str = ""
    effort: str = ""
    # Caller-supplied create-or-retrieve key (``ccc new-job -K``); None = none. UNIQUE
    # across rows via a partial index, so one key names exactly one job — how a retrying
    # automation re-finds the job it already registered instead of making a second one.
    idempotency_key: str | None = None
    # Who registered a future job: '' = the user, 'automated' = an ``AI_AUTOMATED`` caller
    # (see automated.py). A stamped job is never auto-started by the daemon's reset fire or
    # the job file's launch toggle; an explicit user start (TUI, CLI, Obsidian) launches it.
    registered_by: str = ""
    # Future-job file mirror (see future_files.py / futuresync.py): the vault-relative
    # path of the draft's markdown file, the sha256 at last sync (echo suppression), when
    # it last synced, and when its file first went missing (0 = present; starts the grace).
    future_file: str | None = None
    future_sync_hash: str | None = None
    future_synced_at: int = 0
    future_missing_since: int = 0
    # Launched from a FUTURE draft (start-job claim / detach backfill); unlaunch keys on it.
    launched_from_draft: bool = False
    archived: bool = False
    created_at: int = 0
    updated_at: int = 0
    # --- handoff lineage (``ccc continue-session``, tp#1300) ---------------------------
    # The successor this session's work moved to (set when its transfer is finalized;
    # makes the status HANDED_OFF), the predecessor it took over from, and the epoch ms
    # of that hand-over. NULL = never handed off (every row written before the columns).
    handed_off_to: str | None = None
    handed_off_from: str | None = None
    handed_off_at: int | None = None
    # The thread this session belongs to: its handoff chain's root session id, copied onto
    # the successor by ``continue-session accept`` (tp#1989). NULL = not recorded (the
    # session is its own root, or a relay before the column existed): ``Store.thread_of``
    # then walks ``handed_off_from``.
    thread_id: str | None = None
    # --- session names (session_names.py) ---------------------------------------------
    # A name set by hand with `ccc name` (origin "manual"); ccc generates none (tp#1808).
    # Older builds also stored "llm" / "fallback" names and adopted hand-typed tab titles
    # ("manual-tab", tab frozen until `ccc name --reset`). Unique (casefolded) among the
    # active rows of every account.
    canonical_name: str | None = None
    canonical_name_origin: str = ""
    # Legacy: the AIM an older build's generated name was derived from.
    name_source_aim: str | None = None
    # The name Claude Code's own registry reports (``claude --name`` / ``/rename``), kept
    # apart from ``canonical_name`` so reconcile never clobbers it, and when that runtime
    # name was first seen equal to the canonical one (0 = not yet).
    observed_runtime_name: str | None = None
    runtime_name_applied_at: int = 0
    # The tab-title core ccc last wrote for this session, a per-write generation counter
    # and the write's epoch ms; later writes are compare-and-swap against it.
    title_written: str | None = None
    title_generation: int = 0
    title_written_at: int = 0
    # The palette badge this session's tab was last confirmed to show and the tab key
    # (surface generation) that showed it (``tabsymbol.stamp_badge``). History, not tab
    # state: releasing the tab binding keeps both. NULL = never recorded.
    tab_badge: str | None = None
    tab_badge_gen: str | None = None
    # Legacy: an older build's failed LLM name upgrades (unused since tp#1808).
    name_upgrade_tries: int = 0
    # DERIVED, not columns: the session's FIRST recorded AIM — revision (1) — and that
    # revision's cheap-model short label, joined off ``aim_history`` by every Store read
    # (see store._SESSION_SELECT). Both are None when the AIM predates history tracking;
    # callers fall back to the live AIM. This is what ``aim_column = "first"`` renders.
    first_aim: str | None = None
    first_short_aim: str | None = None


# Future-job launch types: how `ccc start-job` turns a draft's prompt into a launch command.
# 'codex-write' (Codex edits the files itself) no longer exists as a mode: old jobs that
# carry it stay readable and start like 'codex'; new ones are offered NEW_JOB_TYPES only.
JOB_TYPES: tuple[str, ...] = ("claude", "codex", "codex-write")
NEW_JOB_TYPES: tuple[str, ...] = ("claude", "codex")
JOB_TYPE_LABELS: dict[str, str] = {
    "claude": "Claude Code (normal)",
    "codex": "Codex delegate (patch)",
}
CODEX_WORKFLOW_NAME = "codex-implement-task-and-claude-review"
CODEX_WORKFLOW_JOB_TYPES = frozenset({"codex", "codex-write"})
CODEX_WORKFLOW_BADGE = "OAI"

# The red left-edge marker on a row whose dependency is UNSATISFIED (see deps.py). Single
# source: the TUI paints it across cols 0-2 (``|`` + ``--`` + ``>``); ``ccc ls`` prefixes a
# hoisted row's line with it; the detail pane shows it before the /depends-on value.
DEP_MARKER = "|-->"


def no_codex_conflict(job_type: str, no_codex: bool) -> str:
    """The reason ``no_codex`` may not be combined with *job_type*, or ``""``.

    The ONE domain rule behind the ``ccc new-job`` refusal, the job-file import
    validation and the launch guard: a ``codex``/``codex-write`` job IS Codex work, so
    banning Codex for it would produce a job that can never do what it says. Refused at
    every write boundary rather than silently dropping one of the two settings.
    """
    if no_codex and job_type in CODEX_WORKFLOW_JOB_TYPES:
        return (
            f"no_codex cannot be combined with job type {job_type!r} — that job type runs "
            "the Codex workflow, so banning Codex would make it unrunnable"
        )
    return ""


def job_launch_prefix(job_type: str) -> str:
    """Prompt prefix for a future job at launch (empty = a normal Claude job).

    A 'codex'/'codex-write' draft launches into ``/codex-implement-task-and-claude-review`` so
    Codex does the implementation and Claude only verifies (see that skill).
    """
    if job_type in CODEX_WORKFLOW_JOB_TYPES:
        return f"/{CODEX_WORKFLOW_NAME} "
    return ""


def now_ms() -> int:
    """Current time in epoch milliseconds (matches Claude Code's timestamps)."""
    return int(time.time() * 1000)


def subgoal_provenance(subgoals: list[Subgoal]) -> str:
    """Human label of who authored a checklist + which AIM revision it tracks.

    e.g. ``auto (claude-haiku-4-5) · from AIM v2`` or ``manual`` (a user-edited list).
    Empty for an empty list. Used by the TUI header so a checklist's origin is never
    ambiguous.
    """
    if not subgoals:
        return ""
    sources = {s.source for s in subgoals}
    models = sorted({s.model for s in subgoals if s.model})
    model = models[0] if len(models) == 1 else (", ".join(models) if models else "")
    src = next(iter(sources)) if len(sources) == 1 else "mixed"
    if src == "user":
        who = "manual"
    elif src == "auto":
        who = f"auto ({model or 'cheap model'})"
    elif src == "agent":
        who = f"agent ({model or 'in-session'})"
    else:
        who = f"mixed ({model})" if model else "mixed"
    rev = max((s.derived_aim_rev for s in subgoals), default=0)
    return f"{who} · from AIM v{rev}" if rev else who


def short_id(session_id: str, width: int = 8) -> str:
    """First *width* chars of a session id — enough to eyeball/disambiguate a row.

    The full id always lives in the row's ``c --resume <id>`` command; this is the
    scannable short form shown on every line so duplicates are obvious at a glance.
    """
    return (session_id or "")[:width].ljust(width)


def humanize_age(epoch_ms: int, now: int | None = None) -> str:
    """Compact age such as ``45s``, ``12m``, ``3h``, ``5d``, ``2w``; ``—`` if unknown."""
    if not epoch_ms:
        return "—"
    now = now if now is not None else now_ms()
    seconds = max(0, (now - epoch_ms) // 1000)
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h"
    days = hours // 24
    if days < 7:
        return f"{days}d"
    return f"{days // 7}w"


def iso_date(epoch_ms: int) -> str:
    """Render an epoch-ms timestamp as a local ``YYYY-MM-DD`` date (empty if 0)."""
    if not epoch_ms:
        return ""

    return datetime.fromtimestamp(epoch_ms / 1000).strftime("%Y-%m-%d")


def iso_datetime(epoch_ms: int) -> str:
    """Render an epoch-ms timestamp as a local ``YYYY-MM-DD HH:MM`` (empty if 0)."""
    if not epoch_ms:
        return ""

    return datetime.fromtimestamp(epoch_ms / 1000).strftime("%Y-%m-%d %H:%M")


def importance_marks(level: int) -> str:
    """Render an importance level as exclamation marks (0..3 -> '', '!', '!!', '!!!')."""
    return "!" * max(0, min(3, level))


def parse_manual_progress(value: str) -> int | None:
    """Parse a manual progress-bar edit: blank → ``None`` (auto), ``"40"``/``"40%"`` → 40.

    Raises :class:`ValueError` on anything else (non-numeric, out of 0..100) so the
    caller can reject the edit and keep the stored value unchanged.
    """
    text = value.strip().removesuffix("%").strip()
    if not text:
        return None
    pct = int(text)
    if not 0 <= pct <= 100:
        raise ValueError(f"progress % out of range 0..100: {pct}")
    return pct


def dumps_todos(todos: list[tuple[str, str]]) -> str:
    """Serialize a ``[(status, subject), …]`` todo list to a JSON string for the store."""
    return json.dumps([[status, subject] for status, subject in todos])


def first_json_object(raw: str | None) -> dict[str, object]:
    """Pull the first ``{...}`` JSON object out of a (possibly chatty) reply; ``{}`` on failure.

    Shared by the LLM-reply parsers (auto-progress sub-goals, AIM scoring) so the
    extraction logic lives in exactly one place.
    """
    if not raw:
        return {}
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def deadline_badge(
    iso: str | None, warn_days: int = 2, today: date | None = None
) -> tuple[str, str]:
    """Return ``(text, severity)`` where severity is green | amber | red | none."""
    if not iso:
        return ("", "none")
    try:
        due = date.fromisoformat(iso)
    except ValueError:
        return (iso, "none")
    today = today if today is not None else date.today()
    days = (due - today).days
    if days < 0:
        return (f"overdue {-days}d", "red")
    if days == 0:
        return ("due today", "red")
    if days <= warn_days:
        return (f"due {days}d", "amber")
    return (f"due {days}d", "green")


def parse_iso_date(iso: str | None) -> date | None:
    """*iso* as a :class:`date`, or ``None`` when unset / not a valid ``YYYY-MM-DD``."""
    if not iso:
        return None
    try:
        return date.fromisoformat(iso.strip())
    except ValueError:
        return None


def scheduled_date(session: Session) -> date | None:
    """A draft's fixed start date (``None`` for non-drafts and unset/invalid dates).

    The single predicate deciding whether a future job belongs to the SCHEDULED
    bucket (core sort, TUI section, dashboard) — an unparseable ``start_date``
    degrades to plain FUTURE behaviour rather than erroring.
    """
    if not session.draft:
        return None
    return parse_iso_date(session.start_date)


def days_until_start(session: Session, today: date | None = None) -> int | None:
    """Days until a draft's fixed start date, when that date is still ahead.

    ``None`` when there is no (valid) start date or the date has arrived — so a
    non-``None`` return means "launching now is N days premature" (drives the
    ``cmd_start_job`` guard and the TUI confirm dialog).
    """
    when = scheduled_date(session)
    if when is None:
        return None
    days = (when - (today if today is not None else date.today())).days
    return days if days > 0 else None


def aim_score_badge(score: int, threshold: int) -> tuple[str, str]:
    """Return ``(text, severity)`` for an AIM specificity score; mirrors ``deadline_badge``.

    ``score`` is 0..100 (or -1 when unscored). Severity drives the AIM color: ``red``
    when the AIM is too vague (below *threshold*), ``green`` when specific, ``none``
    (no paint) when unscored. ``text`` is a short badge ("vague") only for the red
    case — callers paint the AIM text itself; this just carries the severity.
    """
    if score < 0:
        return ("", "none")
    if score < threshold:
        return ("vague", "red")
    return ("", "green")


def short_version(version: str | None) -> str:
    """The patch component of a Claude Code version, for the narrow ``ver`` column.

    ``"2.1.193"`` → ``"193"`` — the bit after the last dot. The ``2.1`` prefix is
    near-constant across sessions, so the column shows only the part that varies.
    Empty string when the version is unknown.
    """
    if not version:
        return ""
    return version.rsplit(".", 1)[-1]


def version_column_text(version: str | None, *, uses_codex_workflow: bool = False) -> str:
    """Text for the narrow ``ver`` column.

    Codex-delegated sessions use a fixed ``OAI`` badge in place of the Claude Code
    patch version. Both strings are three cells wide, preserving existing alignment.
    (A SCHEDULED draft row doesn't use this at all — its compact start date spans
    the importance + ver cells, see ``short_date_label`` / ``tui._add_session_row``.)
    """
    return CODEX_WORKFLOW_BADGE if uses_codex_workflow else short_version(version)


def short_date_label(when: date) -> str:
    """Compact ``D.M.YY`` form of a date (2026-08-11 → ``11.8.26``).

    Used where horizontal space is scarce: the SCHEDULED row's leftmost cells,
    where the label spans the importance (!!!) and ver columns without widening
    either beyond what their normal content needs.
    """
    return f"{when.day}.{when.month}.{when.year % 100}"


def models_readout(session: Session) -> str:
    """Plain model label of a draft's configured pair for the ``model`` column.

    When overseer and executor are the same model (the common case — ``opus ▸ opus``
    is redundant noise in a narrow column) the single name is returned; otherwise the
    ``<overseer> ▸ <executor>`` pair. Shown in the ``model`` column for future-job (draft)
    rows — the TUI colour-codes each model name per
    :data:`command_center.views.tui._LLM_STYLE`; ``ccc ls`` renders it plain. Both names
    come straight from the row (default ``opus`` for each).
    """
    if session.llm_overseer == session.llm_exec:
        return session.llm_overseer
    return f"{session.llm_overseer} {LLM_ARROW} {session.llm_exec}"


def aim_column_first(aim_column: str) -> bool:
    """Whether the ``/aim`` column renders revision (1), from the ``aim_column`` config.

    Only the explicit ``"latest"`` opts back into the current-AIM column; anything else
    (including an empty or misspelled value) keeps the default first-AIM rendering.
    """
    return (aim_column or "").strip().lower() != "latest"


def synthesize_aim_revision(session: Session) -> AimRevision:
    """One :class:`AimRevision` from a session's live AIM — the pre-history fallback.

    A session whose AIM predates ``aim_history`` tracking has no recorded revisions; the
    peek panel, ``ccc aim-history`` and ``ccc show`` all fall back to this one
    synthetic revision so the progression is never shown empty. Callers guard on a truthy
    ``session.aim`` before calling (the ``or ""`` only satisfies the type checker).
    """
    return AimRevision(
        session.aim or "",
        session.aim_score,
        session.aim_changed_at or session.created_at,
        session.short_aim,
    )


def closed_status(session: Session, done: bool = False) -> Status:
    """The status of a session whose process is gone: DONE, HANDED_OFF (tp#1300) or PARKED."""
    if done or session.done:
        return Status.DONE
    return Status.HANDED_OFF if session.handed_off_to else Status.PARKED


HANDOFF_MARKER_WIDTH = 10  # "⇢ " + 8-char id: the same width on every row


def handoff_marker(session: Session) -> str:
    """``"⇢ <8-char successor id>"`` for a handed-off session, else ``""`` (tp#1300).

    Always :data:`HANDOFF_MARKER_WIDTH` cells when set (the arrow is one cell), so a
    view that puts it in front of a column shifts every handed-off row by the same amount.
    """
    target = (session.handed_off_to or "").strip()
    return f"⇢ {target[:8]:<8}" if target else ""


def derive_status(
    live: LiveSession | None,
    stored: Session | None,
    halted: bool = False,
    background: bool = False,
    codex_waiting: bool = False,
    *,
    turn_active: bool | None = None,
) -> Status:
    """Combine the live raw status, process liveness, the done flag and a rate-limit halt.

    ``halted`` is the transcript-derived signal (``Adapter.is_halted``) that the
    session's last turn ended in a Claude rate-limit error ("You've hit your … limit ·").
    It only applies to a still-open (alive) session — a closed one is PARKED regardless —
    and ranks below ``done`` (a finished session is finished even if its last turn 429'd).

    ``done`` wins over everything EXCEPT a live busy turn: a session marked done while
    the agent is literally mid-turn shows WORKING (▶) until that turn ends — the ✓
    appears the moment it stops being busy. Like SNOOZED / WAITING_CODEX this is
    derived live, never sticky: the next reconcile after the turn flips it to DONE.

    ``background`` is the live signal (``Adapter.has_background_task``) that the session
    has a still-running background task it spawned (e.g. a ``run_in_background`` shell).
    It only refines an otherwise-IDLE alive session into SNOOZED — never overrides
    working / waiting-for-input / halted — so it auto-clears the moment the task exits.

    ``codex_waiting`` is the account-level Codex quota signal, already gated by the
    caller to sessions using the Codex implementation workflow. It occupies the same
    otherwise-IDLE slot as SNOOZED, but with explicit precedence: SNOOZED wins when a
    live background task exists; otherwise an idle Codex-workflow session whose quota
    is exhausted becomes WAITING_CODEX until the reset window passes.

    ``turn_active`` is the transcript's open-turn signal, read through
    :func:`effective_status`: a ``shell`` raw status with ``turn_active is False`` is an
    idle session holding a background shell (SNOOZED when ``background``), not WORKING.
    ``None`` (unknown, the default) keeps ``shell`` busy.

    The ladder itself is :func:`livestatus.derive_status_value` (stdlib, shared with the
    lean status line); this wraps its value into :class:`Status`.
    """
    return Status(
        derive_status_value(
            (live.raw_status, bool(live.alive)) if live is not None else None,
            (bool(stored.done), stored.handed_off_to or "") if stored is not None else None,
            halted,
            background,
            codex_waiting,
            turn_active=turn_active,
        )
    )
