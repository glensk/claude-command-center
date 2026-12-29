#!/usr/bin/env python3
"""``ccc inspect -s ID -j`` — what a session last said and the decision it needs.

data: ``{state, live, last_reply (≤ 1500, tail kept), last_prompt (≤ 500, head kept),
decision | null, cwd, config_dir, account, actions, brief}``. The transcript parse is
:mod:`command_center.adapters.claude_bridge` (the S-INSPECT reference parser); the live
registry status overrides the transcript's own state when the session is running.
``decision`` is the pending AskUserQuestion (source ``ask_user_question``) or, only while
idle, the ``You [decision]:`` lines of the last reply's ``## To-do list`` (source
``todo_line``); its ``context`` carries the session's AIM, a ticket id found in the AIM,
and ``recent_summary``.

``recent_summary`` comes from the ccc LLM purpose ``voice-brief`` (through
``llm_custom_command`` only, :data:`BRIEF_TIMEOUT_SEC` budget), cached per transcript
(inode + size) in ``voice-brief-cache.json`` under ccc's state dir; with no router, a
failed call or ``--no-llm`` it falls back to the first three sentences of the last reply.
A transcript that does not parse is ``ok: false, code: transcript_unknown``.

Additive fields (schema_version stays 1; every one is ``null`` / ``[]`` when absent):
``cwd`` (the session's working dir), ``config_dir`` + ``account`` (the resolved Claude
account config dir and its configured label, as in ``ccc sessions -j``), ``actions``
(every ``You [kind]: text`` line of the current turn's ``## To-do list`` as
``{kind, text, tp_id, brief_ref, brief}``, whatever the state — a relay acts on them only
while ``state`` is ``idle``) and ``brief`` (the pending picker's ``**Decision brief**``
block from the assistant text right before the AskUserQuestion call, raw, ≤ 4000 chars,
head kept). See :mod:`command_center.adapters.claude_bridge` (``todo_actions``,
``decision_brief``, ``decision_briefs``). ``turn_active`` (bool; ``null`` only when it
cannot be told, never for a parsed transcript): the transcript says a main-chain turn is
open (a turn in progress — a ``<task-notification>`` user record opens one — or a pending
picker), from the transcript alone whatever the registry says; ``state`` keeps the registry
word, so an idle session holding a background task reads ``state: busy, turn_active:
false``. ``raw_status``: the registry's own word before the §6 mapping (``shell``, ``busy``,
…), ``null`` when the session is not live — diagnostics only.

``ccc inspect -b -N -j`` (:func:`run_inspect_batch`) answers for the 1 to
:data:`BATCH_MAX` session ids on stdin (:func:`batch_ids`) in one start. JSON Lines, each
flushed at once: ``{"batch": 1, "n": <ids>}``; per id, in input order, ``{"begin": <id>}``
directly before its reading and ``{"id": <id>, "envelope": {…}}`` after it; last ``{"end":
<ids answered>}``. ``batch`` is the version of this format. An envelope is the single
call's, read from registry, store and transcript at that moment; whatever goes wrong with
one session stays in its envelope (``too_large`` above :data:`ENVELOPE_MAX_BYTES`). The exit
code is 0 once ``end`` is out. ccc sets no time limit: a caller that needs one measures from
``begin``. A batch never calls a model.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first

import json
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from . import bridge_target
from .adapters import claude_bridge as cb
from .adapters.claude_agents import contract_status
from .bridge_json import EXIT_OK, BridgeError, emit, envelope, outcome, usage
from .bridge_send import inspect_transcript
from .bridge_target import find_live, is_live

if TYPE_CHECKING:
    from .bridge_target import BridgeDeps

BRIEF_TIMEOUT_SEC = 10.0
BRIEF_CACHE_MAX = 200
LIVE_STATES = frozenset({"busy", "idle", "waiting", "blocked"})
TICKET_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_-]{0,15}#\d+\b")
_BRIEF_REPLY_MAX = 4000
#: ``ccc inspect -b``: the version of its line format, its most ids, the characters it
#: accepts on stdin and the largest envelope it prints (encoded bytes).
BATCH_VERSION = 1
BATCH_MAX = 200
BATCH_STDIN_MAX = 65536
ENVELOPE_MAX_BYTES = 4 * 1024 * 1024

_BRIEF_PROMPT = """You brief a person, by voice, on an AI coding session that needs a decision.
Session goal: {aim}

The session's latest reply (may be cut):
{reply}

The decision it needs:
{questions}

In at most three short spoken sentences say what the session is building, why, and \
what it is waiting for. Plain text only: no markdown, no lists, no quotes."""


def _cache_path(deps: BridgeDeps) -> Path:
    return deps.lock_dir().parent / "voice-brief-cache.json"


def _cache_read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _cache_write(path: Path, data: dict[str, Any]) -> None:
    if len(data) > BRIEF_CACHE_MAX:
        for key in sorted(data, key=lambda k: data[k].get("at", 0))[: len(data) - BRIEF_CACHE_MAX]:
            data.pop(key, None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except OSError:
        pass


def _clean_summary(text: str) -> str:
    flat = " ".join(text.replace("*", "").replace("#", "").split())
    return cb.cap_head(flat, cb.SUMMARY_MAX)


def recent_summary(  # pylint: disable=too-many-positional-arguments
    deps: BridgeDeps,
    session_id: str,
    transcript: Path,
    ins: cb.Inspection,
    aim: str,
    use_llm: bool,
) -> str:
    """The ``voice-brief`` summary (cached per transcript size), else the fallback."""
    fallback = cb.recent_summary(ins.last_reply)
    if not use_llm:
        return fallback
    try:
        st = transcript.stat()
    except OSError:
        return fallback
    key = f"{st.st_ino}:{st.st_size}"
    cache_path = _cache_path(deps)
    cache = _cache_read(cache_path)
    hit = cache.get(session_id)
    if isinstance(hit, dict) and hit.get("key") == key and isinstance(hit.get("summary"), str):
        return str(hit["summary"])
    questions = "\n".join(
        f"- {q.text} Options: " + "; ".join(str(o["label"]) for o in q.options)
        for q in ins.questions
    )
    prompt = _BRIEF_PROMPT.format(
        aim=aim or "(not set)",
        reply=cb.cap_tail(ins.last_reply, _BRIEF_REPLY_MAX),
        questions=questions or "(none)",
    )
    try:
        out = deps.llm(prompt, aim[:160], BRIEF_TIMEOUT_SEC)
    except Exception:  # pylint: disable=broad-exception-caught  # the fallback always works
        out = None
    summary = _clean_summary(out or "")
    from . import llm, llm_pending  # pylint: disable=import-outside-toplevel

    if not summary:
        if llm.consume_skip("voice-brief"):
            llm_pending.mark("voice-brief", session_id)  # tp#1697: the daemon re-runs it
        return fallback
    cache[session_id] = {"key": key, "summary": summary, "at": deps.now_ms()}
    _cache_write(cache_path, cache)
    llm_pending.clear("voice-brief", session_id)
    return summary


def run_inspect(deps: BridgeDeps, session_id: str, *, use_llm: bool = True) -> dict[str, Any]:
    """The ``ccc inspect`` data object (raises :class:`BridgeError`)."""
    live = None
    try:
        live = find_live(deps, session_id)
    except Exception:  # pylint: disable=broad-exception-caught  # registry is optional here
        live = None
    with deps.store() as store:
        row = store.get(session_id)
    if live is None and row is None:
        raise BridgeError("unknown_session", f"session {session_id} is not known to ccc")
    cwd = (live.cwd if live else "") or (row.cwd if row else "")
    config_dir = (live.config_dir if live else "") or (row.config_dir if row else "")
    path = deps.transcript(cwd, session_id, config_dir)
    if path is None or not path.is_file():
        raise BridgeError("transcript_missing", f"no transcript found for session {session_id}")
    ins = inspect_transcript(path)
    alive = is_live(live)
    # the registry's own word (diagnostics) and its §6 mapping (``shell`` — a shell tool
    # running, or an idle session holding a background task — is ``busy``)
    raw_status = (live.raw_status or None) if live is not None and alive else None
    raw = contract_status(raw_status) if raw_status else ""
    state = raw if raw in LIVE_STATES else ins.transcript_state
    aim = (row.aim or "").strip() if row is not None and row.aim else ""
    decision = ins.decision(state, "")
    if decision is not None:
        decision["context"] = {
            "aim": aim or None,
            "ticket": (m.group(0) if (m := TICKET_RE.search(aim)) else None),
            "recent_summary": recent_summary(deps, session_id, path, ins, aim, use_llm),
        }
    return {
        "state": state,
        "live": alive,
        "last_reply": cb.cap_tail(ins.last_reply, cb.LAST_REPLY_MAX),
        "last_prompt": cb.cap_head(ins.last_prompt, cb.LAST_PROMPT_MAX),
        "decision": decision,
        "cwd": cwd or None,
        **account_fields(config_dir),
        "launch_profile": (row.launch_profile or None) if row is not None else None,
        "actions": ins.actions,
        "brief": ins.brief,
        "turn_active": ins.turn_active,
        "raw_status": raw_status,
    }


def batch_ids(stdin: TextIO | None) -> list[str]:
    """The session ids of a batch, in input order, each once; a usage error otherwise.

    One full session id per line, blank lines ignored, read to the end of *stdin*.
    """
    from .bridge_inputs import parse_session  # pylint: disable=import-outside-toplevel

    if stdin is None or stdin.isatty():
        raise usage("stdin_required", "the session ids must come on stdin, one per line")
    try:
        text = stdin.read(BATCH_STDIN_MAX + 1)
    except UnicodeDecodeError as exc:
        raise usage("invalid_session", "stdin is not text in the expected encoding") from exc
    if len(text) > BATCH_STDIN_MAX:
        raise usage("usage", f"more than {BATCH_STDIN_MAX} characters on stdin")
    lines = [line.strip() for line in text.split("\n")]
    ids = list(dict.fromkeys(parse_session(line[:80]) for line in lines if line))
    if not 1 <= len(ids) <= BATCH_MAX:
        raise usage("usage", f"{len(ids)} session ids on stdin (1 to {BATCH_MAX})")
    return ids


def _batch_envelope(session_id: str) -> str:
    """The envelope ``ccc inspect -s ID -N -j`` prints for *session_id*, as JSON text."""
    env, _code = outcome(
        lambda: run_inspect(bridge_target.default_deps(), session_id, use_llm=False)
    )
    try:
        text = json.dumps(env, ensure_ascii=False)
        size = len(text.encode(sys.stdout.encoding or "utf-8"))
    except Exception as exc:  # pylint: disable=broad-exception-caught  # half a surrogate pair
        error = BridgeError("internal", f"the answer cannot be printed: {type(exc).__name__}")
        return json.dumps(envelope(False, None, error))
    if size > ENVELOPE_MAX_BYTES:
        error = BridgeError("too_large", f"answer of {size} bytes (max {ENVELOPE_MAX_BYTES})")
        return json.dumps(envelope(False, None, error))
    return text


def run_inspect_batch(ids: list[str]) -> int:
    """Print the JSON Lines of ``ccc inspect -b`` for *ids* (see the module text)."""
    emit({"batch": BATCH_VERSION, "n": len(ids)})
    for session_id in ids:
        emit({"begin": session_id})
        # the envelope goes out as the text the single call prints, never re-serialised
        text = _batch_envelope(session_id)
        sys.stdout.write(f'{{"id": "{session_id}", "envelope": {text}}}\n')
        sys.stdout.flush()
    emit({"end": len(ids)})
    return EXIT_OK


def account_fields(config_dir: str) -> dict[str, str | None]:
    """``{config_dir, account}`` of a session: the resolved account config dir and its
    configured label (the one ``ccc sessions -j`` shows); both ``None`` when the session's
    account is unknown (``""``) — never guessed."""
    if not config_dir:
        return {"config_dir": None, "account": None}
    from . import accounts

    try:
        resolved = str(Path(config_dir).expanduser().resolve())
    except OSError:
        resolved = config_dir
    try:
        label: str | None = accounts.account_label(config_dir) or None
    except Exception:  # pylint: disable=broad-exception-caught  # a label is optional
        label = None
    return {"config_dir": resolved, "account": label}
