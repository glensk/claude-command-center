#!/usr/bin/env python3
"""A session's card, rendered from the store: the ``ccc show`` view.

Pure: no vault path, no scrubber, nothing written. ``ccc show`` prints
:func:`render_text` (or :func:`build_card` as JSON) for one session — the store's facts
plus, on request, the full conversation rendered by :mod:`command_center.sessionmd` (the
segments the ``ccc peek`` session tab shows). Same trust level as ``ccc peek``: stdout
only, nothing persisted, so no scrub.

The section renderers (:func:`render_prompts`, :func:`render_aim_history`) are
byte-stable: they embed no timestamp, only the session's stable fields.
"""

# pylint: disable=wrong-import-position  # the direct-run shim comes first

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


from pathlib import Path
from typing import Any

from . import config, livestatus, resume_target, transcript_cache
from .adapters import ClaudeAdapter
from .future_files import cwd_to_repo, display_hash
from .models import (
    DEFAULT_LLM,
    AimRevision,
    Session,
    Status,
    TranscriptScan,
    iso_date,
    model_label,
    synthesize_aim_revision,
)
from .sessionmd import escape_fences
from .store import Store
from .transcript_cache import TranscriptView

# ``## Prompts`` caps (pathological-session guard): keep at most the last N prompts and
# cap the rendered body at N bytes. The most recent are kept; a note flags any trim.
# Individual prompt text is never truncated — whole older prompts are dropped instead.
PROMPTS_MAX = 200
PROMPTS_MAX_BYTES = 256 * 1024

# Per-session transcript view cache: session id → ((mtime_ns, size), view). One pass over a
# transcript yields BOTH the prompts and the session-tab segments (see :func:`view_for`);
# a long-lived process re-reads only a transcript whose identity moved.
VIEW_CACHE: dict[str, tuple[tuple[int, int], TranscriptView]] = {}

# ``ccc show -j`` schema: bump on a breaking change of the key set or a value's type.
SCHEMA_VERSION = 1

# The phases a card reports (``phase`` key): a future job, a live/parked session, a
# finished one. ``archived`` is reported on its own (it is orthogonal to the phase).
PHASE_DRAFT = "draft"
PHASE_RUNNING = "running"
PHASE_PARKED = "parked"
PHASE_DONE = "done"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def observed_model_label(
    adapter: ClaudeAdapter, session: Session, scan: TranscriptScan | None = None
) -> str:
    """The session's OBSERVED model (from its transcript) as a ccc choice label, else "".

    *scan* is the session's transcript-scan row (the persisted fact, refreshed against
    the file by the caller when it can), so the label is read off the row and a frozen
    transcript costs one ``stat()`` instead of a tail read. Without one (a stub adapter
    with no ``scan_transcript``) it falls back to the live probe.

    ``observed_model`` is a concrete-adapter capability (like ``has_background_task`` /
    ``uses_codex_workflow``), NOT part of the ``Adapter`` protocol — probe it defensively
    so a stub adapter degrades to "". Any read error also degrades to "" (including the
    ``OSError`` the transcript readers raise — a read failure is not the fact "no model";
    see ``scan_transcript`` § Property P): a card render must never crash on a malformed
    transcript. Byte-stable: the observed model is fixed for a frozen transcript and
    changes only when the session actually switches models.
    """
    if scan is not None:
        return model_label(scan.model)
    fn = getattr(adapter, "observed_model", None)
    if fn is None:
        return ""
    try:
        return model_label(fn(session.cwd, session.session_id))
    except Exception:  # pylint: disable=broad-exception-caught
        # Contains the OSError the transcript readers raise: a read failure is not the
        # fact "no model" (see scan_transcript § Property P), and a card render must
        # never crash on it.
        return ""


def view_for(adapter: ClaudeAdapter, session: Session) -> TranscriptView:
    """The session's transcript view (prompts + session segments) from ONE pass over the file.

    Resolves the transcript once and reads it with
    :func:`command_center.transcript_cache.read_view` (parity-tested against the two walks
    ``ccc peek`` used to make), cached per process on ``(mtime_ns, size)`` — so a RUNNING
    transcript that grows re-reads while a frozen one is read once. A missing or
    unreadable transcript is the empty view: no prompts and the empty-body note.
    """
    tpath = adapter.transcript_path(session.cwd, session.session_id)
    if tpath is None:
        return transcript_cache.empty_view()
    try:
        st = tpath.stat()
    except OSError:
        return transcript_cache.empty_view()
    ident = (st.st_mtime_ns, st.st_size)
    cached = VIEW_CACHE.get(session.session_id)
    if cached is not None and cached[0] == ident:
        return cached[1]
    view = transcript_cache.read_view(tpath)
    VIEW_CACHE[session.session_id] = (ident, view)
    return view


def transcript_path(session: Session) -> Path:
    """The cwd-scoped Claude Code transcript path of *session* (may not exist)."""
    projects = config.claude_home() / "projects"
    found = livestatus.project_transcript(projects, session.cwd, session.session_id)
    if found is not None:
        return found
    return projects / livestatus.project_slug(session.cwd) / f"{session.session_id}.jsonl"


# ---------------------------------------------------------------------------
# prompts + AIM history sections (shared source, byte-stable)
# ---------------------------------------------------------------------------
def numbered_item(index: int, text: str, *, tag: str = "") -> list[str]:
    """One markdown ordered-list item (``N. text``) as a list of lines.

    Multi-line *text* stays one valid list item: continuation lines are indented to the
    width of the ``N. `` marker (a blank line is emitted truly blank — a valid loose-item
    paragraph break). An optional *tag* becomes a parenthesised prefix (``N. (tag) text``),
    used by the AIM-history metadata.
    """
    marker = f"{index}. "
    indent = " " * len(marker)
    head = f"{marker}({tag}) " if tag else marker
    parts = text.split("\n")
    lines = [head + parts[0]]
    lines.extend(indent + part if part.strip() else "" for part in parts[1:])
    return lines


def render_prompts(
    prompts: list[str], *, max_items: int | None = None, max_bytes: int | None = None
) -> str:
    """Numbered markdown list of the session's prompts, oldest first (matches ``ccc peek``).

    Guarded for a pathological session by two caps — at most the last *max_items* prompts
    (default :data:`PROMPTS_MAX`), and *max_bytes* of rendered body (default
    :data:`PROMPTS_MAX_BYTES`) — keeping the most recent and prefixing a ``showing last N
    of M`` note when either trims. Individual prompt text is never truncated (whole older
    prompts are dropped instead).
    """
    cap_items = PROMPTS_MAX if max_items is None else max_items
    cap_bytes = PROMPTS_MAX_BYTES if max_bytes is None else max_bytes
    total = len(prompts)
    if total == 0:
        return "(no prompts in this session yet)"
    window = prompts[-cap_items:] if total > cap_items else list(prompts)

    def _body(items: list[str]) -> str:
        lines: list[str] = []
        for index, text in enumerate(items, 1):
            # A pasted terminal snippet can open a code fence it never closes at
            # line start — which would swallow the whole rest of the file (headings,
            # the full-session wikilink …). Escape line-leading fence runs.
            lines.extend(numbered_item(index, escape_fences(text)))
        return "\n".join(lines)

    body = _body(window)
    while len(window) > 1 and len(body.encode("utf-8")) > cap_bytes:
        window = window[1:]
        body = _body(window)
    if len(window) < total:
        body = f"_showing last {len(window)} of {total} prompts_\n\n{body}"
    return body


def revisions_for(session: Session, revisions: list[AimRevision]) -> list[AimRevision]:
    """AIM history with the same pre-tracking fallback ``ccc peek`` / ``aim-history`` use.

    A session whose AIM predates history tracking has no rows; synthesise one from its live
    AIM so the ``## AIM history`` section (and the first-aim slug) are never empty.
    """
    if not revisions and session.aim:
        return [synthesize_aim_revision(session)]
    return revisions


def render_aim_history(revisions: list[AimRevision]) -> str:
    """Numbered markdown list of the AIM progression — ``1.`` oldest → ``N.`` current.

    Mirrors ``ccc aim-history``'s content choices (score, current marker, short label) but
    embeds NO per-revision timestamp, so the file's only timestamps stay ``created`` /
    ``last_response`` / ``done_at`` (the byte-stability contract).
    """
    if not revisions:
        return "(no AIM set for this session yet)"
    total = len(revisions)
    lines: list[str] = []
    for index, rev in enumerate(revisions, 1):
        tag = f"{rev.score}%" if rev.score >= 0 else "—"
        if index == total:
            tag += " · current"
        lines.extend(numbered_item(index, rev.aim, tag=tag))
        if rev.short_aim:
            lines.append(f"{' ' * len(f'{index}. ')}↳ short: {rev.short_aim}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# ``ccc show``: the card as data, as text
# ---------------------------------------------------------------------------
def phase_of(session: Session) -> str:
    """The card's lifecycle phase: draft, done, parked or running (in that precedence)."""
    if session.draft:
        return PHASE_DRAFT
    if session.done:
        return PHASE_DONE
    if session.status == Status.PARKED.value:
        return PHASE_PARKED
    return PHASE_RUNNING


def build_card(  # pylint: disable=too-many-locals  # one flat record, one place
    store: Store,
    session: Session,
    adapter: ClaudeAdapter,
    git_base: Path,
    *,
    conversation: bool = False,
) -> dict[str, Any]:
    """The session's card as one JSON-ready dict (``ccc show -j``, schema 1).

    Every key is always present (``None`` / ``""`` / ``[]`` when unset) so a consumer
    never probes for one; the draft-only keys (``prompt``, ``start_date``,
    ``start_when``) are ``None`` for a launched session. ``conversation`` holds the
    rendered conversation (the ``ccc peek`` session-tab segments) only when
    *conversation* is set, else ``None``. The observed model is read off the persisted
    transcript-scan row (no transcript read), else probed.
    """
    sid = session.session_id
    history = revisions_for(session, store.list_aim_history(sid))
    subgoals = store.list_subgoals(sid)
    checked, total = store.progress(sid)
    scan = store.get_transcript_scan(sid)
    is_draft = bool(session.draft)
    target = resume_target.ResumeTargets(adapter).resolve(session)
    body: str | None = None
    if conversation:
        body = "".join(text for text, _tag in view_for(adapter, session).segments)
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": sid,
        "id": display_hash(sid),
        "phase": phase_of(session),
        "status": session.status,
        "archived": bool(session.archived),
        "repo": cwd_to_repo(session.cwd, git_base),
        "cwd": session.cwd,
        "aim": session.aim or "",
        "first_aim": history[0].aim if history else "",
        "short_aim": (history[-1].short_aim if history else "") or session.short_aim or "",
        "aim_history": [
            {"aim": rev.aim, "score": rev.score, "short_aim": rev.short_aim or ""}
            for rev in history
        ],
        "next_step": session.next_step or "",
        "summary": session.summary or "",
        "blocked_on": session.blocked_on or "",
        "subgoals": [{"text": sg.text, "checked": bool(sg.checked)} for sg in subgoals],
        "progress": {"checked": checked, "total": total},
        "job_type": session.job_type or "claude",
        "llm_overseer": session.llm_overseer or DEFAULT_LLM,
        "llm_exec": session.llm_exec or DEFAULT_LLM,
        "model": observed_model_label(adapter, session, scan),
        "effort": session.effort or "",
        "importance": session.importance,
        "deadline": session.deadline or "",
        "depends_on": session.depends_on or "",
        "created": iso_date(session.created_at),
        "last_response": iso_date(session.last_response_at),
        "done_at": iso_date(session.done_at),
        "transcript": str(transcript_path(session)),
        "resume": "" if is_draft else f"c --resume {sid}",
        # ``cwd`` is the folder as recorded; the command works in ``resume_cwd`` (its checkout
        # may have moved), or nowhere while ``resume_problem`` is set.
        "resume_cwd": "" if is_draft else target.folder,
        "resume_problem": "" if is_draft else target.problem,
        "prompt": (session.prompt or session.aim or "") if is_draft else None,
        "start_date": (session.start_date or "") if is_draft else None,
        "start_when": (session.start_when or "") if is_draft else None,
        "conversation": body,
    }


def _section(title: str, body: str) -> str:
    """One ``## title`` block; an empty body reads ``(none)`` so no heading dangles."""
    return f"## {title}\n\n{body.strip() or '(none)'}"


def render_text(card: dict[str, Any]) -> str:
    """The human ``ccc show`` view of a :func:`build_card` dict (markdown-ish, no colour)."""
    head = [
        f"{card['id']}  {card['phase']}"
        + (" (archived)" if card["archived"] else "")
        + f"  ·  status {card['status']}",
        f"session      {card['session_id']}",
        f"repo         {card['repo']}",
        f"models       overseer {card['llm_overseer']} · exec {card['llm_exec']}"
        + (f" · observed {card['model']}" if card["model"] else "")
        + (f" · effort {card['effort']}" if card["effort"] else ""),
        f"job type     {card['job_type']}",
    ]
    prog = card["progress"]
    if prog["total"]:
        head.append(f"progress     {prog['checked']}/{prog['total']}")
    for label, key in (
        ("deadline", "deadline"),
        ("depends on", "depends_on"),
        ("created", "created"),
        ("last reply", "last_response"),
        ("done at", "done_at"),
        ("start date", "start_date"),
        ("when", "start_when"),
    ):
        if card[key]:
            head.append(f"{label:<12} {card[key]}")
    revisions = [
        AimRevision(aim=r["aim"], score=r["score"], created_at=0, short_aim=r["short_aim"])
        for r in card["aim_history"]
    ]
    aim_body = card["aim"]
    if card["short_aim"]:
        aim_body = f"{aim_body}\n\n↳ short (current): {card['short_aim']}"
    sg_body = "\n".join(
        f"- [{'x' if sg['checked'] else ' '}] {sg['text']}" for sg in card["subgoals"]
    )
    parts = ["\n".join(head), _section("AIM", aim_body)]
    if card["phase"] == PHASE_DRAFT:
        parts.append(_section("Prompt", card["prompt"] or ""))
    parts += [
        _section("AIM history", render_aim_history(revisions)),
        _section("Next step", card["next_step"]),
        _section("Sub-goals", sg_body),
        _section("Summary", card["summary"]),
        _section("Blocked on", card["blocked_on"]),
    ]
    transcript_body = f"`{card['transcript']}`"
    if card["resume"]:
        transcript_body += f"\n\nResume: `{card['resume']}`"
        if card["resume_problem"]:
            transcript_body += f" ({card['resume_problem']})"
        else:
            transcript_body += f" in `{card['resume_cwd']}`"
    parts.append(_section("Transcript", transcript_body))
    if card["conversation"] is not None:
        parts.append(_section("Conversation", card["conversation"]))
    return "\n\n".join(parts) + "\n"
