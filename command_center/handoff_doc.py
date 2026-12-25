#!/usr/bin/env python3
"""The handoff document of ``ccc continue-session`` (tp#1300): template and validation.

The source session fills :func:`template` (package data
``command_center/assets/handoff/template.md``, read through ``importlib.resources`` so a
non-editable install works) and ``continue-session start`` hands the result to a NEW
session. Every path that produces a handoff — the model-written one and the capped-seat
``--capped`` summary — goes through :func:`validate`, which fails closed:

* strict UTF-8, at most :data:`MAX_BYTES` (24 KB);
* no control characters except newline and tab;
* every section of :data:`REQUIRED_SECTIONS` present as a ``## `` heading with a
  non-empty body (HTML comments — the template's guidance — do not count);
* credential shapes scrubbed through :mod:`command_center.scrub` (``mirror_scrub_cmd``,
  fail-closed: no scrubber or a withheld scrub rejects the document);
* the sha256 of the vouched text is what the transfer snapshot records.

A rejected document leaves the source session and every ownership record unchanged —
nothing has been written yet when validation runs.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports,too-many-lines  # shim first; one module

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any

MAX_BYTES = 24 * 1024

REQUIRED_SECTIONS = (
    "Goal and done-condition",
    "Current state",
    "Decisions and constraints",
    "tp ownership",
    "Repositories, files, worktrees",
    "Subagent continuations",
    "Background restarts",
    "Open items and questions",
    "First steps",
)

#: D1: the three sections the MODEL writes; the other six are filled by ccc from the facts.
MODEL_SECTIONS = ("Current state", "Decisions and constraints", "First steps")
CODE_SECTIONS = tuple(t for t in REQUIRED_SECTIONS if t not in MODEL_SECTIONS)
MODEL_MAX_BYTES = 10 * 1024  # D9: the model part (and a legacy document's model share)
#: tp#1681 L3c: a model-WRITTEN part (``start -f``) carries at most this many characters of
#: section bodies (comments not counted); the facts are ccc's, the model writes pointers.
MODEL_MAX_CHARS = 2500
SCRUB_MARGIN = 2 * 1024  # D9: composition budgets MAX_BYTES - this; the scrubber may lengthen
MAX_LEVEL = 11  # compose cut tiers (0 = nothing cut; 11 = the floor + the hard guard)
NOTES_DROP_LEVEL = 8  # a legacy document's model notes become a pointer from this tier on
COMPACT_LEVEL = 9  # held tp items as one line each
COLLAPSE_LEVEL = 10  # the remaining fact lists become one pointer line each
FACTS_FLOOR_RESERVE = 2048  # bytes the hard guard keeps free for the model part
RESTART_LINES = 5  # commits kept per repo from cut tier 2 on
TITLE_MAX_BYTES = 80  # tier 9: a held item's title
BLOCKED_MAX_BYTES = 100  # tier 9: a held item's blocked reason
TAIL_MAX_BYTES = 120  # tier 9: a held item's remaining fields
FLOOR_LINE_BYTES = 240  # tier 11: one question, You line or warning
BRIEF_FLOOR_BYTES = 1200  # tier 11: one decision brief
SHELL_LINE_BYTES = 300  # tier 11: one shell restart line
FLOOR_WRAP_BYTES = 100  # tier 11: the comma-joined held ids wrap at about this width

_HEADING_RE = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_ALLOWED_CONTROLS = frozenset("\n\t")


def template() -> str:
    """The fixed handoff template (package data)."""
    return (files("command_center") / "assets" / "handoff" / "template.md").read_text(
        encoding="utf-8"
    )


@dataclass
class HandoffDoc:
    """The outcome of :func:`validate`: the vouched text and its digest, or the errors."""

    text: str = ""
    sha256: str = ""
    labels: tuple[str, ...] = ()  # scrubber labels (names only, never values)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when the document passed every check."""
        return not self.errors


def _norm(title: str) -> str:
    return " ".join(title.lower().split())


def sections(text: str) -> dict[str, str]:
    """``{normalized heading: body}`` for every ``## `` section (comments stripped)."""
    out: dict[str, str] = {}
    matches = list(_HEADING_RE.finditer(text))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = _COMMENT_RE.sub("", text[match.end() : end]).strip()
        out.setdefault(_norm(match.group(1)), body)
    return out


def _control_errors(text: str) -> list[str]:
    bad = sorted(
        {
            f"U+{ord(ch):04X}"
            for ch in text
            if ch not in _ALLOWED_CONTROLS and unicodedata.category(ch) == "Cc"
        }
    )
    return [f"control character(s) not allowed: {', '.join(bad)}"] if bad else []


def check_structure(text: str) -> list[str]:
    """Structural errors of *text* (size, control characters, required sections)."""
    errors: list[str] = []
    size = len(text.encode("utf-8"))
    if size > MAX_BYTES:
        errors.append(f"handoff is {size} bytes; the cap is {MAX_BYTES}")
    errors += _control_errors(text)
    found = sections(text)
    for title in REQUIRED_SECTIONS:
        body = found.get(_norm(title))
        if body is None:
            errors.append(f"missing section: ## {title}")
        elif not body:
            errors.append(f"empty section: ## {title} (write 'none' if nothing applies)")
    return errors


def validate(raw: bytes | str, *, scrub_policy: str | None = None) -> HandoffDoc:
    """Validate a handoff document and scrub credential shapes; fail closed.

    *scrub_policy* is the scrubber command (``None`` = the configured
    ``mirror_scrub_cmd``). The structure is checked BEFORE scrubbing (no scrubber call for a
    document that is rejected anyway) and again AFTER it (the scrubber must not have broken
    a section).
    """
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            return HandoffDoc(errors=[f"handoff is not valid UTF-8 (byte {exc.start})"])
    else:
        text = raw
    return _validated(text, scrub_policy)[0]


def _validated(text: str, scrub_policy: str | None) -> tuple[HandoffDoc, int]:
    """:func:`validate` of *text* plus the scrubbed size in bytes (``-1`` = never scrubbed)."""
    errors = check_structure(text)
    if errors:
        return HandoffDoc(errors=errors), -1
    scrubbed, labels, refusal = _scrub(text, scrub_policy)
    if refusal:
        return HandoffDoc(errors=[refusal]), -1
    size = len(scrubbed.encode("utf-8"))
    errors = check_structure(scrubbed)
    if errors:
        return HandoffDoc(errors=["after scrubbing: " + e for e in errors]), size
    digest = hashlib.sha256(scrubbed.encode("utf-8")).hexdigest()
    return HandoffDoc(text=scrubbed, sha256=digest, labels=labels), size


def _scrub(
    text: str, scrub_policy: str | None, timeout: float | None = None
) -> tuple[str, tuple[str, ...], str]:
    """``(scrubbed text, labels, refusal)`` through the fail-closed handoff scrub."""
    from . import config, scrub  # local: scrub resolution spawns a probe

    policy = config.load_config().mirror_scrub_cmd if scrub_policy is None else scrub_policy
    resolution = scrub.resolve_scrubber(policy)
    if resolution.scrubber is None:
        return "", (), f"credential scrub withheld: {resolution.reason}"
    limit = scrub.SCRUB_TIMEOUT_S if timeout is None else timeout
    result = scrub.scrub(resolution.scrubber, text, timeout=limit)
    if not result.ok:
        return "", (), f"credential scrub withheld: {result.reason}"
    return result.text, result.labels, ""


def scrub_text(
    text: str, scrub_policy: str | None = None, *, timeout: float | None = None
) -> tuple[str, str]:
    """``(scrubbed text, refusal)``: a handoff sidecar through the SAME fail-closed scrub as
    the handoff itself (tp#2172 D1/D2); a refusal leaves the text empty."""
    scrubbed, _labels, refusal = _scrub(text, scrub_policy, timeout)
    return scrubbed, refusal


# ------------------------------------------------------------------ model part + compose


def escape_headings(text: str) -> str:
    """Backslash the first ``#`` of every line matching ``^ {0,3}#`` (D16).

    ``_HEADING_RE`` needs a column-0 ``##``, so inserted free text can never open a section
    (``sections()`` keeps the FIRST occurrence of a name, so a copied ``## First steps``
    would otherwise replace the real one). Fences do not protect: the split ignores them.
    """
    return re.sub(r"(?m)^( {0,3})#", r"\1\\#", text)


@dataclass
class ModelPart:
    """The model-written input of ``start``: the three sections (+ legacy code-section notes)."""

    sections: dict[str, str] = field(default_factory=dict)  # MODEL_SECTIONS title -> body
    notes: dict[str, str] = field(default_factory=dict)  # legacy: CODE_SECTIONS title -> body
    legacy: bool = False
    raw: str = ""
    sha256: str = ""
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when the input passed every check."""
        return not self.errors


def _decode(raw: bytes | str) -> tuple[str, list[str]]:
    if isinstance(raw, str):
        return raw, []
    try:
        return raw.decode("utf-8"), []
    except UnicodeDecodeError as exc:
        return "", [f"handoff is not valid UTF-8 (byte {exc.start})"]


def _model_bodies(found: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    out: dict[str, str] = {}
    errors: list[str] = []
    for title in MODEL_SECTIONS:
        body = found.get(_norm(title))
        if body is None:
            errors.append(f"missing section: ## {title}")
        elif not body:
            errors.append(f"empty section: ## {title} (write 'none' if nothing applies)")
        else:
            out[title] = body
    return out, errors


def validate_model_part(raw: bytes | str) -> ModelPart:
    """Strict check of a 3-section model part (D1, D9); never scrubs (compose does)."""
    text, errors = _decode(raw)
    if errors:
        return ModelPart(errors=errors)
    size = len(text.encode("utf-8"))
    if size > MODEL_MAX_BYTES:
        errors.append(
            f"model part is {size} bytes; the cap is {MODEL_MAX_BYTES} — shorten it "
            "(ccc fills the facts itself)"
        )
    errors += _control_errors(text)
    stripped = _COMMENT_RE.sub("", text)
    allowed = {_norm(t) for t in MODEL_SECTIONS}
    for match in _HEADING_RE.finditer(stripped):
        if _norm(match.group(1)) not in allowed:
            errors.append(
                f"unexpected section: ## {match.group(1).strip()} — write only "
                + ", ".join(f"## {t}" for t in MODEL_SECTIONS)
            )
    bodies, missing = _model_bodies(sections(stripped))
    errors += missing
    if errors:
        return ModelPart(errors=errors)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return ModelPart(sections=bodies, raw=text, sha256=digest)


_TITLES = {_norm(t): t for t in REQUIRED_SECTIONS}


def model_chars_error(raw: bytes | str) -> str:
    """Why a model-WRITTEN part is too long (tp#1681 L3c), naming its largest section; ``""``.

    Counts the characters of every section body (HTML comments stripped, so the template's
    guidance never counts) against :data:`MODEL_MAX_CHARS`. Only the ``start -f`` path
    applies it: a code-generated part (``--facts-only``, ``--capped``) is cut to fit instead.
    Undecodable input is left to :func:`parse_model_file` (``""`` here).
    """
    text, errors = _decode(raw)
    if errors:
        return ""
    sizes = {title: len(body) for title, body in sections(text).items() if body}
    total = sum(sizes.values())
    if total <= MODEL_MAX_CHARS:
        return ""
    largest = max(sizes, key=lambda title: sizes[title])
    return (
        f"model part is {total} chars; the cap is {MODEL_MAX_CHARS} — shorten "
        f"## {_TITLES.get(largest, largest)} ({sizes[largest]} chars) first: ccc fills the facts "
        "itself, so write decisions and next actions, and point to facts instead of copying them"
    )


#: The line that ends a model section cut by :func:`fit_model_part` (tp#2172 D1); the
#: successor's preamble names the sidecar with the full text and refers to this word.
CONTINUED = "… (continued in the full model part named in the preamble)"
FIT_KEEP_CHARS = 200  # a section this short is kept whole while the others are cut


def _model_sections(text: str) -> list[tuple[str, str]]:
    """``[(heading as written, body)]`` of *text*, comments stripped, first occurrence of a
    name only (as :func:`sections` keeps it)."""
    stripped = _COMMENT_RE.sub("", text)
    matches = list(_HEADING_RE.finditer(stripped))
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for index, match in enumerate(matches):
        name = _norm(match.group(1))
        if name in seen:
            continue
        seen.add(name)
        end = matches[index + 1].start() if index + 1 < len(matches) else len(stripped)
        out.append((match.group(1).strip(), stripped[match.end() : end].strip()))
    return out


def model_chars(raw: bytes | str) -> int:
    """The characters of every section body of *raw* (comments stripped); 0 if undecodable."""
    text, errors = _decode(raw)
    return 0 if errors else sum(len(body) for _title, body in _model_sections(text))


def _cut_chars(body: str, limit: int) -> str:
    """*body* cut at a line boundary to at most *limit* characters; when not even its
    first line fits, that line is clipped."""
    if len(body) <= limit:
        return body
    kept: list[str] = []
    used = 0
    for line in body.splitlines():
        size = len(line) + (1 if kept else 0)
        if used + size > limit:
            break
        kept.append(line)
        used += size
    if not "".join(kept).strip():
        return body.lstrip().splitlines()[0][: max(0, limit)].rstrip()
    return "\n".join(kept).rstrip()


def _shares(sizes: list[int], budget: int) -> list[int]:
    """Each body's character share of *budget*: short bodies whole (while they take at most
    half of it), the others cut proportionally to their length."""
    small = [s if s <= FIT_KEEP_CHARS else 0 for s in sizes]
    if sum(small) > budget // 2:
        small = [0] * len(sizes)
    rest = budget - sum(small)
    large = sum(s for s, kept in zip(sizes, small, strict=True) if not kept) or 1
    return [kept or (s * rest) // large for s, kept in zip(sizes, small, strict=True)]


def fit_model_part(raw: bytes | str) -> tuple[str, str]:
    """``(kept, full)``: a model-WRITTEN part (``start -f``) inside :data:`MODEL_MAX_CHARS`
    (tp#2172 D1); ``full`` is the whole input when it was cut, else ``""``.

    Never refuses: each section body is cut proportionally to its length at a line boundary
    (a body of at most :data:`FIT_KEEP_CHARS` stays whole) and ends with a
    :data:`CONTINUED` line; the cut bodies plus their markers stay inside the cap. Comments
    and text outside sections are dropped from the cut part (``full`` keeps them).
    Undecodable input gives ``("", "")`` (:func:`parse_model_file` reports it).
    """
    text, errors = _decode(raw)
    if errors:
        return "", ""
    found = _model_sections(text)
    sizes = [len(body) for _title, body in found]
    if sum(sizes) <= MODEL_MAX_CHARS:
        return text, ""
    marker = len(CONTINUED) + 1
    budget = MODEL_MAX_CHARS - marker * sum(1 for s in sizes if s)
    parts = ["# Handoff", ""]
    for (title, body), share in zip(found, _shares(sizes, max(0, budget)), strict=True):
        if len(body) > share:
            kept = _cut_chars(body, share)
            body = f"{kept}\n{CONTINUED}" if kept else CONTINUED
        parts += [f"## {title}", "", body, ""]
    return "\n".join(parts), text


def parse_model_file(raw: bytes | str) -> ModelPart:
    """The ``start -f`` file: a 3-section model part, or a legacy full document (D2, D9).

    A file with a NON-EMPTY body under any code-filled section name is legacy: those bodies
    become ``### Model notes`` (cut to the shared model budget by :func:`compose`). An empty
    code heading (the template left as it was) is ignored.
    """
    text, errors = _decode(raw)
    if errors:
        return ModelPart(errors=errors)
    found = sections(text)
    notes = {t: found[_norm(t)] for t in CODE_SECTIONS if found.get(_norm(t))}
    if not notes:  # a plain model part (empty code headings from the template are dropped)
        code = {_norm(t) for t in CODE_SECTIONS}
        kept = [
            ln
            for ln in _COMMENT_RE.sub("", text).splitlines()
            if not ((m := _HEADING_RE.match(ln)) and _norm(m.group(1)) in code)
        ]
        return validate_model_part("\n".join(kept) if len(kept) != len(text.splitlines()) else text)
    control = _control_errors(text)
    bodies, missing = _model_bodies(found)
    if control or missing:
        return ModelPart(errors=control + missing)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return ModelPart(sections=bodies, notes=notes, legacy=bool(notes), raw=text, sha256=digest)


def model_digest(model: ModelPart, snapshot_id: str) -> str:
    """D2: the transfer's ``prompt_sha256`` = sha256(model part sha + snapshot id)."""
    return hashlib.sha256(f"{model.sha256}\n{snapshot_id}".encode()).hexdigest()


def _cut_to(text: str, limit: int) -> str:
    """*text* cut at a line boundary to at most *limit* bytes."""
    if len(text.encode("utf-8")) <= limit:
        return text
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        size = len(line.encode("utf-8")) + 1
        if used + size > limit:
            break
        kept.append(line)
        used += size
    return "\n".join(kept)


def _fit_model(model: ModelPart, model_path: str) -> tuple[dict[str, str], dict[str, str], bool]:
    """The three bodies and the legacy notes inside the shared 10 KB (D9); ``cut`` flag."""
    bodies = dict(model.sections)
    total = sum(len(b.encode("utf-8")) for b in bodies.values())
    cut = False
    if total > MODEL_MAX_BYTES:  # only a legacy document can get here (validate rejects it)
        share = MODEL_MAX_BYTES // len(MODEL_SECTIONS)
        bodies = {
            t: _cut_to(b, share) + f"\n… cut — full original: {model_path}"
            if len(b.encode("utf-8")) > share
            else b
            for t, b in bodies.items()
        }
        total = sum(len(b.encode("utf-8")) for b in bodies.values())
        cut = True
    remaining = max(0, MODEL_MAX_BYTES - total)
    notes: dict[str, str] = {}
    for title in CODE_SECTIONS:
        body = model.notes.get(title)
        if not body:
            continue
        size = len(body.encode("utf-8"))
        if size <= remaining:
            notes[title] = body
            remaining -= size
            continue
        cut = True
        part = _cut_to(body, remaining) if remaining > 0 else ""
        notes[title] = (part + "\n" if part else "") + f"… cut — full original: {model_path}"
        remaining = 0
    return bodies, notes, cut


@dataclass
class Composed:
    """One composition: the text, the tier it needed and whether model text was cut."""

    text: str
    level: int
    model_cut: bool = False
    rest: str = ""  # tp#2172 D2: the fact records moved out for size (the facts-rest sidecar)


def _one(value: Any) -> str:
    if value is None or value in ("", [], {}):
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return " ".join(str(value).split())


def _kv(fields: dict[str, Any], skip: tuple[str, ...] = ()) -> tuple[str, list[str]]:
    """``(inline k=v text, multi-line blocks)`` of *fields* (empty values dropped)."""
    parts: list[str] = []
    blocks: list[str] = []
    for key, value in fields.items():
        if key in skip or value in (None, "", [], {}):
            continue
        if isinstance(value, str) and "\n" in value:
            blocks.append(f"  {key}:\n" + "\n".join(f"    {ln}" for ln in value.splitlines()))
        else:
            parts.append(f"{key}={_one(value)}")
    return ", ".join(parts), blocks


def _generic(fact: dict[str, Any], skip: tuple[str, ...] = ()) -> list[str]:
    inline, blocks = _kv(fact["fields"], skip)
    return [f"- {fact['kind']} {fact['key']}: {inline}".rstrip(": "), *blocks]


def _box_ids(boxes: Any) -> list[str]:
    out = []
    for box in boxes if isinstance(boxes, list) else []:
        out.append(str(box.get("id", box)) if isinstance(box, dict) else str(box))
    return out


def _clip(text: str, limit: int, suffix: str = "…") -> str:
    """*text* cut to at most *limit* UTF-8 bytes, ending in *suffix* when it was cut."""
    if len(text.encode("utf-8")) <= limit:
        return text
    room = max(0, limit - len(suffix.encode("utf-8")))
    return text.encode("utf-8")[:room].decode("utf-8", "ignore").rstrip() + suffix


#: Tier 9 renders these fields of a held item itself (or drops them).
_TP_COMPACT_FIELDS = (
    "tp_id",
    "title",
    "state",
    "repo",
    "tp_priority",
    "plan_path",
    "boxes_done",
    "boxes_total",
    "next_open_boxes",
    "decisions",
    "blocked",
    "hold",
    "assumptions",
    "start_condition",
    "awaiting_pickup",
    "candidate",
    "open_follow_ups",
    "headless_runs",
)


def _released(f: dict[str, Any]) -> bool:
    """A ``tp release``d item: the record stays, claim, drive and role are all off."""
    hold = f.get("hold")
    return isinstance(hold, dict) and not any(hold.get(k) for k in ("claim", "drive", "role"))


def _tp_compact(f: dict[str, Any]) -> str:
    """Tier 9: one line per held item (title, plan, blocked kind + reason, assumptions)."""
    line = f"- tp#{f.get('tp_id')} [{_one(f.get('state'))}] "
    line += _clip(_one(f.get("title")), TITLE_MAX_BYTES)
    where = [x for x in (_one(f.get("repo")), _one(f.get("tp_priority"))) if x]
    if where:
        line += f" ({', '.join(where)})"
    if _released(f):
        line += " — record only"
    if f.get("plan_path"):
        line += f"; plan {_one(f['plan_path'])} {f.get('boxes_done')}/{f.get('boxes_total')}"
    blocked = f.get("blocked")
    if isinstance(blocked, dict) and blocked:
        reason = _clip(_one(blocked.get("reason")), BLOCKED_MAX_BYTES)
        line += f"; blocked: {_one(blocked.get('kind')) or '?'} — {reason}"
    elif blocked:
        line += f"; blocked: {_clip(_one(blocked), BLOCKED_MAX_BYTES)}"
    assumptions = f.get("assumptions")
    if assumptions:
        count = len(assumptions) if isinstance(assumptions, list) else 1
        line += f"; {count} assumption{'s' if count != 1 else ''}"
    rest, blocks = _kv(f, _TP_COMPACT_FIELDS)
    tail = ", ".join(x for x in (rest, *(b.strip() for b in blocks)) if x)
    if tail:
        line += "; " + _clip(" ".join(tail.split()), TAIL_MAX_BYTES)
    return line


def _tp_floor(held: list[dict[str, Any]]) -> list[str]:
    """Tier 11: the held ids with their state, comma-joined and wrapped (never dropped)."""
    out: list[str] = []
    line = ""
    for f in held:
        tag = f"{_one(f.get('state'))}, record" if _released(f) else _one(f.get("state"))
        entry = f"tp#{f.get('tp_id')} [{tag}]"
        if line and len(f"{line}, {entry}".encode()) > FLOOR_WRAP_BYTES:
            out.append(f"- {line}")
            line = entry
        else:
            line = f"{line}, {entry}" if line else entry
    if line:
        out.append(f"- {line}")
    return out


def _tp_held_entry(f: dict[str, Any]) -> str:
    """One item of the ``held:`` line: ``tp#N [state] plan …/<file> d/t next <box>``."""
    entry = f"tp#{f.get('tp_id')} [{_one(f.get('state'))}]"
    if _released(f):
        entry += " record only"
    if f.get("plan_path"):
        entry += f" plan …/{_one(f['plan_path']).rsplit('/', 1)[-1]}"
        if f.get("boxes_done") is not None and f.get("boxes_total") is not None:
            entry += f" {f.get('boxes_done')}/{f.get('boxes_total')}"
        boxes = _box_ids(f.get("next_open_boxes"))
        if boxes:
            entry += f" next {boxes[0]}"
    return entry


def _tp_held_details(f: dict[str, Any]) -> list[str]:
    """The indented lines under ``held:`` for ONE item: what a successor must not miss."""
    tag = f"  tp#{f.get('tp_id')}"
    out: list[str] = []
    blocked = f.get("blocked")
    if isinstance(blocked, dict) and blocked:
        reason = _clip(_one(blocked.get("reason")), BLOCKED_MAX_BYTES)
        out.append(f"{tag} blocked: {_one(blocked.get('kind')) or '?'} — {reason}")
    elif blocked:
        out.append(f"{tag} blocked: {_clip(_one(blocked), BLOCKED_MAX_BYTES)}")
    for key, label in (("start_condition", "start"), ("awaiting_pickup", "pickup")):
        if f.get(key):
            out.append(f"{tag} {label}: {_clip(_one(f[key]), TAIL_MAX_BYTES)}")
    hold = f.get("hold")
    if isinstance(hold, dict) and hold and not _released(f):
        parts = [
            k if v is True else f"{k}={_one(v)}"
            for k, v in hold.items()
            if k != "id" and v not in (None, False, "", [], {})
        ]
        if parts:
            out.append(f"{tag} hold: {_clip(', '.join(parts), TAIL_MAX_BYTES)}")
    elif hold and not isinstance(hold, dict):
        out.append(f"{tag} hold: {_clip(_one(hold), TAIL_MAX_BYTES)}")
    decisions = f.get("decisions")
    if decisions:
        listed = decisions if isinstance(decisions, list) else [decisions]
        newest = _clip(_one(listed[-1]), TITLE_MAX_BYTES)
        out.append(f"{tag} decisions: {len(listed)}, newest: {newest}")
    assumptions = f.get("assumptions")
    if assumptions:
        count = len(assumptions) if isinstance(assumptions, list) else 1
        out.append(f"{tag} {count} assumption{'s' if count != 1 else ''}")
    return out


def _tp_minimal(held: list[dict[str, Any]], keys: list[str], ref: str) -> list[tuple[str, bool]]:
    """Below tier 9: the held items on ONE ``held:`` line (tp#1681 L3c2).

    Under it one indented line each for a blocked reason, start condition, pickup,
    non-default hold, decisions (count + newest) and assumptions; then ONE pointer line
    naming the fact keys (title, repo, follow-ups, … live there).
    """
    out = [("- held: " + "; ".join(_tp_held_entry(f) for f in held), True)]
    for f in held:
        out += [(ln, True) for ln in _tp_held_details(f)]
    out.append(
        (
            f"… per-item fields: ccc continue-session facts {ref} -k <key> ({', '.join(keys)})",
            False,
        )
    )
    return out


OVERSEEN_HEADER = "Overseen via dispatcher (released, not claimed; accept moves the plan rows):"
OVERSEEN_MAX_BYTES = 160  # from tier 9: one overseen item line


def _overseen(f: dict[str, Any], level: int) -> str:
    """One dispatcher-overseen item (tp#2622): its open launch, else its next box."""
    head = f"- tp#{f.get('tp_id')}"
    launch, nxt = f.get("launch"), f.get("next")
    launch = launch if isinstance(launch, dict) else None
    nxt = nxt if isinstance(nxt, dict) else None
    if level >= MAX_LEVEL:
        words: tuple[Any, ...]
        if launch:
            words = ("launch", launch.get("id"), launch.get("box_id"), launch.get("state"))
        elif nxt:
            words = ("next", nxt.get("box_id"), nxt.get("action"))
        else:
            words = ("no open launch",)
        return f"{head} overseen: " + " ".join(w for w in map(_one, words) if w)
    title = _clip(_one(f.get("title")), TITLE_MAX_BYTES)
    line = f"{head} {title} — " if title else f"{head} — "
    if launch:
        what = " ".join(
            w for w in map(_one, (launch.get("id"), launch.get("box_id"), launch.get("state"))) if w
        )
        line += f"launch {what}"
        if _one(launch.get("wait_reason")):
            line += f": {_one(launch.get('wait_reason'))}"
    elif nxt and _one(nxt.get("box_id")):
        line += f"no open launch; next box {_one(nxt['box_id'])} ({_one(nxt.get('action'))}"
        line += f": {_one(nxt['reason'])})" if _one(nxt.get("reason")) else ")"
    elif nxt:
        line += f"next: {_one(nxt.get('action')) or '?'}"
        line += f" ({_one(nxt['reason'])})" if _one(nxt.get("reason")) else ""
    else:
        line += "no open launch"
    return _clip(line, OVERSEEN_MAX_BYTES) if level >= COMPACT_LEVEL else line


def _tp_item(fact: dict[str, Any], level: int) -> list[str]:
    """Tier 9+: one line per held item (below tier 9 :func:`_tp_minimal` renders them)."""
    del level
    return [_tp_compact(fact["fields"])]


def _agent(fact: dict[str, Any], level: int, ref: str) -> list[str]:
    f = fact["fields"]
    out = [
        f"- agent {f.get('agent_id')} ({_one(f.get('agent_type'))}, {_one(f.get('status'))}): "
        f"{_one(f.get('description'))}"
    ]
    relaunch = f.get("relaunch")
    finished = f.get("status") == "finished" and not relaunch
    if level >= MAX_LEVEL:  # the floor: id, status and spec path; the rest is one pointer
        out[0] = _clip(out[0], TAIL_MAX_BYTES)
        if f.get("spec_path"):
            out.append(f"  spec_path: {_one(f['spec_path'])}")
        if relaunch or f.get("result_inline"):
            what = (
                "relaunch + result"
                if relaunch and f.get("result_inline")
                else ("relaunch (Agent call)" if relaunch else "result")
            )
            out.append(f"  {what}: ccc continue-session facts {ref} -k {fact['key']}")
        return out
    if finished and level >= 3:  # history, already delivered: a pointer, not the result
        if f.get("result_path"):
            out.append(f"  result_path: {_one(f['result_path'])}")
        return out
    for key in ("cwd", "model", "isolation", "spec_path", "result_path", "capsule_path"):
        if f.get(key):
            out.append(f"  {key}: {_one(f[key])}")
    if isinstance(relaunch, dict) and relaunch:
        # the relay hooks rendered this Agent call once; it is carried verbatim (one line)
        out.append(f"  relaunch (Agent call): {json.dumps(relaunch, ensure_ascii=False)}")
    inline = str(f.get("result_inline") or "")
    cut = bool(f.get("result_truncated"))
    if inline and level >= 4 and len(inline.encode("utf-8")) > 1024:
        inline, cut = _cut_to(inline, 1024), True
    if inline:
        out.append("  result:")
        out += [f"    {ln}" for ln in inline.splitlines()]
        if cut:
            out.append(f"    … cut — full: {f.get('result_path') or ref}")
    return out


def _shell_lines(shells: list[dict[str, Any]], level: int = 0) -> list[str]:
    declared = [s for s in shells if s["fields"].get("classification") == "declared-restartable"]
    other = [s for s in shells if s not in declared]
    limit = SHELL_LINE_BYTES if level >= MAX_LEVEL else 0
    out: list[str] = []
    for fact in declared:
        f = fact["fields"]
        line = (
            f"- restart: `{_one(f.get('command'))}` (cwd {_one(f.get('cwd'))}) — "
            f"{_one(f.get('reason'))}"
        )
        out.append(_clip(line, limit) if limit else line)
    if other:
        out.append("Decide before restarting (evidence only — judge each; do not blindly re-run):")
        for fact in other:
            f = fact["fields"]
            line = (
                f"- `{_one(f.get('command'))}` (cwd {_one(f.get('cwd'))}); "
                f"{_one(f.get('description'))}; {_one(f.get('reason'))}"
            )
            out.append(_clip(line, limit) if limit else line)
    return out


def _session_lines(fact: dict[str, Any]) -> list[str]:
    f = fact["fields"]
    out = [f"AIM (done-condition): {_one(f.get('aim')) or 'none set'}"]
    if f.get("deadline"):
        out.append(f"Deadline: {_one(f['deadline'])}")
    out.append(
        f"Source session {f.get('session_id')} on account {_one(f.get('account'))}, "
        f"cwd {_one(f.get('cwd'))}, model {_one(f.get('model')) or 'unknown'}"
    )
    return out


def _render_plain(  # pylint: disable=too-many-return-statements,too-many-branches
    fact: dict[str, Any], level: int, ref: str
) -> list[str]:
    kind, f = fact["kind"], fact["fields"]
    if kind == "session":
        return _session_lines(fact)
    if kind == "subgoal":
        return [f"- [{'x' if f.get('checked') else ' '}] sub-goal: {_one(f.get('text'))}"]
    if kind == "lineage":
        return [f"Lineage: from {_one(f.get('handed_off_from')) or '-'}"]
    if kind == "transcript":
        return [f"Predecessor transcript (evidence only): {_one(f.get('path'))}"]
    if kind == "tp_item":
        return _tp_item(fact, level)
    if kind == "tp_filed":
        return [f"- tp#{f.get('tp_id')} [{_one(f.get('state'))}] {_one(f.get('title'))}"]
    if kind == "overseen":
        return [_overseen(f, level)]
    if kind == "question":
        return [f"- ? tp#{f.get('tp_id')} {_one(f.get('source'))}: {_one(f.get('detail'))}"]
    if kind == "agent":
        return _agent(fact, level, ref)
    if kind == "decision_brief":
        from . import decision_briefs  # local: it needs the transcript adapter

        return decision_briefs.render(f)
    if kind == "last_reply":
        from . import last_reply  # local: the same

        return last_reply.render(f, ref)
    if kind == BRIEF_MOVED:
        return [_moved_line(fact, level, ref)]
    if kind == "warning":
        return [f"⚠ {_one(f.get('message'))}"]
    if kind == "worktree" and level >= 5:
        return [f"- worktree {_one(f.get('path'))} ({_one(f.get('branch'))})"]
    return _generic(fact)


def _brief_cut(lines: list[str], suffix: str) -> list[str]:
    """Tier 11: a decision brief or the last reply in at most :data:`BRIEF_FLOOR_BYTES` bytes,
    lines kept; a cut one ends in *suffix*."""
    return _clip("\n".join(lines), BRIEF_FLOOR_BYTES, suffix).splitlines()


def _moved_line(fact: dict[str, Any], level: int, ref: str) -> str:
    """The one line that stays for a question whose brief :func:`_spill` moved out. At tier 11
    the question is cut to :data:`FLOOR_LINE_BYTES`, the command never."""
    fields = fact["fields"]
    what = "brief moved for size" if fields.get("found") else "brief NOT FOUND, write a new one"
    tail = f"` — {what}: ccc continue-session facts {ref} -k {fact['key']}"
    head = f"- `You [decision]: {_one(fields.get('question'))}"
    if level >= MAX_LEVEL:
        head = _clip(head, FLOOR_LINE_BYTES - _bytes(tail))
    return head + tail


def _floor_cut(lines: list[str], key: str) -> list[str]:
    """Tier 11: a question / You line / warning as ONE line of at most 240 bytes."""
    line = " ".join(" ".join(lines).split())
    return [_clip(line, FLOOR_LINE_BYTES, f" … -k {key}")]


_COLLAPSE = {  # kind -> (cut tier, noun)
    "tp_filed": (1, "filed (not held) items"),
    "wait": (6, "waits/schedules"),
    "schedule": (6, "waits/schedules"),
    "schedule_unknown": (6, "waits/schedules"),
}
#: Tier 10: these lists become ONE bare pointer line each (no ``-k``: a list is no one key).
_COLLAPSE_LISTS = {
    "worktree": "worktrees",
    "plan": "plans",
    "commit": "commits",
    "owned_file": "owned files",
    "keepwarm": "keep-warm entries",
    "keepwarm_timer": "keep-warm timers",
    "relay_latch": "relay latches",
    "headless_run": "headless runs",
    "todo_list": "to-do lists",
    "debate_pause": "debate pauses",
    "cron": "cron jobs",
    "await": "awaits",
    "subgoal": "sub-goals",
}
#: The never-cut sections: the hard guard cuts them last, and never their protected lines.
_PROTECTED_SECTIONS = (
    "Goal and done-condition",
    "tp ownership",
    "Background restarts",
    "Open items and questions",
    "Subagent continuations",
)
_FLOOR_KINDS = ("question", "you_line", "warning")
BRIEF_MOVED = "brief_moved"  # composition only: what stays for a brief moved for size
#: Every line rendered from these kinds is protected.
_PROTECTED_KINDS = (
    "tp_item",
    "overseen",
    "shell",
    "decision_brief",
    "last_reply",
    BRIEF_MOVED,
    *_FLOOR_KINDS,
)
Rendered = dict[str, list[tuple[str, bool]]]  # section -> [(line, protected)]


def _section_of(fact: dict[str, Any]) -> str:
    title = str(fact.get("section"))
    return title if title in REQUIRED_SECTIONS else "Open items and questions"


def _protected(kind: str, line: str) -> bool:
    """Is *line* (rendered from a fact of *kind*) on the never-cut list?"""
    if kind in _PROTECTED_KINDS:
        return True
    if kind == "session":
        return line.startswith(("AIM ", "Deadline:"))
    if kind == "agent":
        return line.startswith("- agent ") or line.lstrip().startswith("spec_path:")
    return False


def _size_of(rendered: Rendered) -> int:
    return sum(len(ln.encode("utf-8")) + 1 for lines in rendered.values() for ln, _ in lines)


def _guard_facts(rendered: Rendered, cap: int, ref: str) -> Rendered:
    """The hard guard of tier 11: cut unprotected lines until the facts fit *cap*.

    Sections are cut from the last to the first, the never-cut sections last; a protected
    line (AIM, held ids, questions, ``You`` lines, warnings, restarts, agent ids and spec
    paths) is never cut. Each cut section ends with ONE ``… cut — full:`` pointer.
    """
    total = _size_of(rendered)
    if total <= cap:
        return rendered
    pointer = f"… cut — full: ccc continue-session facts {ref}"
    order = [t for t in reversed(REQUIRED_SECTIONS) if t not in _PROTECTED_SECTIONS]
    order += [t for t in reversed(REQUIRED_SECTIONS) if t in _PROTECTED_SECTIONS]
    out = dict(rendered)
    for title in order:
        if total <= cap:
            break
        lines = out[title]
        free = [i for i, (_ln, keep) in enumerate(lines) if not keep]
        if not free:
            continue
        total += len(pointer.encode("utf-8")) + 1
        dropped: set[int] = set()
        for i in reversed(free):
            if total <= cap:
                break
            dropped.add(i)
            total -= len(lines[i][0].encode("utf-8")) + 1
        out[title] = [x for i, x in enumerate(lines) if i not in dropped] + [(pointer, False)]
    return out


def _facts_lines(
    doc: dict[str, Any], level: int, ref: str, facts_cap: int | None = None
) -> dict[str, list[str]]:
    """Render the snapshot's facts per section at cut tier *level* (code facts only).

    At :data:`MAX_LEVEL` a *facts_cap* (bytes) applies the hard guard (:func:`_guard_facts`).
    """
    rendered = _render_facts(doc, level, ref)
    if facts_cap is not None and level >= MAX_LEVEL:
        rendered = _guard_facts(rendered, facts_cap, ref)
    return {title: [ln for ln, _keep in lines] for title, lines in rendered.items()}


def _render_facts(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    doc: dict[str, Any], level: int, ref: str
) -> Rendered:
    """:func:`_facts_lines` with a never-cut flag on every line (the guard's input)."""
    facts = sorted(
        enumerate(doc.get("facts", [])), key=lambda p: (int(p[1].get("priority", 4)), p[0])
    )
    out: Rendered = {t: [] for t in REQUIRED_SECTIONS}
    shells: list[dict[str, Any]] = []
    cut: dict[tuple[str, str], list[dict[str, Any]]] = {}
    lists: dict[tuple[str, str], int] = {}  # tier 10: (section, noun) -> count
    commits: dict[str, int] = {}
    owned: dict[str, int] = {}
    held: list[dict[str, Any]] = []
    held_keys: list[str] = []
    tp_slot: tuple[str, int] | None = None  # where the first held item sits
    seen_msgs = {_one(f["fields"].get("message")) for _, f in facts if f.get("kind") == "warning"}
    for _, fact in facts:
        kind, section = fact["kind"], _section_of(fact)
        if kind == "shell":
            shells.append(fact)
            continue
        collapse = _COLLAPSE.get(kind)
        if collapse and level >= collapse[0]:
            cut.setdefault((section, collapse[1]), []).append(fact)
            continue
        if kind in _COLLAPSE_LISTS and level >= COLLAPSE_LEVEL:
            bucket = (section, _COLLAPSE_LISTS[kind])
            lists[bucket] = lists.get(bucket, 0) + 1
            continue
        if kind == "tp_item":
            if tp_slot is None:
                tp_slot = (section, len(out[section]))
            held.append(fact["fields"])
            held_keys.append(str(fact["key"]))
            if level < COMPACT_LEVEL or level >= MAX_LEVEL:
                continue
        if (
            kind == "agent"
            and level >= 5
            and fact["fields"].get("status") == "finished"
            and not fact["fields"].get("relaunch")  # a relayed agent is a continuation
        ):
            cut.setdefault((section, "finished subagents"), []).append(fact)
            continue
        if kind == "commit" and level >= 2:
            repo = _one(fact["fields"].get("repo"))
            commits[repo] = commits.get(repo, 0) + 1
            if commits[repo] > RESTART_LINES:
                cut.setdefault((section, "older commits"), []).append(fact)
                continue
        if kind == "owned_file" and level >= 7:
            owned[section] = owned.get(section, 0) + 1
            if owned[section] > 10:
                cut.setdefault((section, "owned files"), []).append(fact)
                continue
        lines = _render_plain(fact, level, ref)
        if level >= MAX_LEVEL and kind in _FLOOR_KINDS:
            lines = _floor_cut(lines, str(fact["key"]))
        if level >= MAX_LEVEL and kind == "decision_brief":
            lines = _brief_cut(lines, f" … (cut) -k {fact['key']}")
        if level >= MAX_LEVEL and kind == "last_reply":
            from . import last_reply  # local: it needs the transcript reader

            lines = _brief_cut(lines, "\n" + last_reply.cut_line(ref))
        if kind == "tp_filed" and not any(
            ln.startswith("Filed, not held") for ln, _keep in out[section]
        ):
            out[section].append(
                ("Filed, not held (this session filed them; accept moves nothing):", False)
            )
        if kind == "overseen" and not any(ln == OVERSEEN_HEADER for ln, _keep in out[section]):
            out[section].append((OVERSEEN_HEADER, True))
        out[section] += [(ln, _protected(kind, ln)) for ln in lines]
    for text in doc.get("warnings", []):
        if _one(text) not in seen_msgs:
            line = f"⚠ {_one(text)}"
            if level >= MAX_LEVEL:
                line = _clip(line, FLOOR_LINE_BYTES)
            out["Open items and questions"].append((line, True))
    if shells:
        out["Background restarts"] += [(ln, True) for ln in _shell_lines(shells, level)]
    if tp_slot is not None and level < COMPACT_LEVEL:
        section, index = tp_slot
        out[section][index:index] = _tp_minimal(held, held_keys, ref)
    elif tp_slot is not None:
        section, index = tp_slot
        if level >= MAX_LEVEL:
            out[section][index:index] = [(ln, True) for ln in _tp_floor(held)]
        out[section].append(
            (f"… per-item fields cut — full: ccc continue-session facts {ref}", False)
        )
    for (section, noun), gone in cut.items():
        first = gone[0]["key"]
        out[section].append(
            (
                f"… {len(gone)} more {noun} — full: ccc continue-session facts {ref} -k {first}",
                False,
            )
        )
    for (section, noun), count in lists.items():
        out[section].append((f"… {count} {noun} — full: ccc continue-session facts {ref}", False))
    return out


def compose(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    model: ModelPart,
    doc: dict[str, Any],
    *,
    level: int = 0,
    ref: str = "<source-session>",
    model_path: str = "<stored original>",
    facts_cap: int | None = None,
) -> Composed:
    """The handoff text from the model part and the facts snapshot *doc* (D1, D9, D16).

    Code facts come first in every section; *level* (0..:data:`MAX_LEVEL`) is the cut tier
    (``compose_checked`` raises it until the text fits *budget*, then once more if the
    scrubber lengthens it). Tiers 1-8 cut lowest priority first (filed items, older commits,
    box texts, result capsules, worktree details, waits, owned files; legacy model notes at
    :data:`NOTES_DROP_LEVEL`); tier 9 renders each held item as one line; tier 10 collapses
    the remaining fact lists into one pointer each; tier 11 is the floor (held items as
    ``tp#N [state]``, questions / ``You`` lines / warnings ≤ 240 B, decision briefs and the
    last reply ≤ 1200 B, restarts ≤ 300 B, agents as id + status + spec path) and, with
    *facts_cap*, the hard guard that cuts the other lines until the facts fit. Never cut: the
    AIM, held tp ids with state, open questions, ``You`` lines, background restarts, agent
    spec paths and warning lines.
    Every inserted free text goes through :func:`escape_headings`; the three model
    sections are copied verbatim.
    """
    bodies, notes, cut = _fit_model(model, model_path)
    lines = _facts_lines(doc, level, ref, facts_cap)
    parts = ["# Handoff", ""]
    for title in REQUIRED_SECTIONS:
        parts += [f"## {title}", ""]
        code = escape_headings("\n".join(lines[title])).strip()
        if code:
            parts += [code, ""]
        if title in bodies:
            parts += [bodies[title].strip(), ""]
        note = notes.get(title)
        if note:
            if level >= NOTES_DROP_LEVEL:
                parts += ["### Model notes", "", f"… cut — full original: {model_path}", ""]
                cut = True
            else:
                parts += ["### Model notes", "", escape_headings(note), ""]
        if not code and title not in bodies and not (note and level < NOTES_DROP_LEVEL):
            parts += ["none", ""]
    return Composed("\n".join(parts).rstrip("\n") + "\n", level, cut)


def _bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _cut_body(body: str, limit: int, model_path: str) -> str:
    """A generated body cut to *limit* bytes: banner and transcript line kept, middle cut."""
    if _bytes(body) <= limit:
        return body
    pointer = f"… cut — full original: {model_path}"
    lines = body.splitlines()
    tail = lines[-1:] if len(lines) > 1 and lines[-1].startswith("Predecessor transcript") else []
    rest = lines[: len(lines) - len(tail)]
    head = rest[:1] if rest and _bytes(rest[0]) <= TAIL_MAX_BYTES else []
    middle = "\n".join(rest[len(head) :])
    avail = limit - _bytes("\n".join([*head, pointer, *tail])) - 1
    kept = _cut_to(middle, avail).strip() if avail > 0 else ""
    return "\n".join([*head, *([kept] if kept else []), pointer, *tail])


def _cut_model(model: ModelPart, room: int, model_path: str) -> ModelPart | None:
    """The generated *model* with its bodies inside *room* bytes (``None``: impossible).

    Current state is cut first, then Decisions; First steps (a short fixed list) never.
    """
    bodies = {t: b.strip() for t, b in model.sections.items()}
    state, decisions = (
        bodies.get(MODEL_SECTIONS[0], ""),
        bodies.get(MODEL_SECTIONS[1], ""),
    )
    left = room - _bytes(bodies.get(MODEL_SECTIONS[2], ""))
    need = _bytes(state) + _bytes(decisions) - left
    floor = _bytes(_cut_body(state, 0, model_path))
    state = _cut_body(state, max(floor, _bytes(state) - max(0, need)), model_path)
    decisions = _cut_body(decisions, max(0, left - _bytes(state)), model_path)
    if not decisions or _bytes(state) + _bytes(decisions) > left:
        return None
    cut = {**bodies, MODEL_SECTIONS[0]: state, MODEL_SECTIONS[1]: decisions}
    return ModelPart(sections=cut, raw=model.raw, sha256=model.sha256)


@dataclass
class _Fit:
    """One fitting pass: the composition, the bytes beside the model bodies, the budget."""

    composed: Composed
    facts: int
    budget: int
    model_bytes: int

    @property
    def size(self) -> int:
        """The composed size in bytes."""
        return _bytes(self.composed.text)

    @property
    def room(self) -> int:
        """Body bytes the model part may have beside these facts."""
        return self.budget - self.facts


def _fit(  # pylint: disable=too-many-arguments
    model: ModelPart,
    doc: dict[str, Any],
    budget: int,
    *,
    ref: str,
    model_path: str,
    generated: bool,
) -> _Fit:
    """Raise the cut tier until the text fits *budget*; a generated part is cut to fit.

    Tier 11 applies the hard guard (``facts_cap = budget - FACTS_FLOOR_RESERVE``). A
    generated part (facts-only / capped) has its bodies cut at tier 10 already when the
    compact facts leave it at least :data:`FACTS_FLOOR_RESERVE` bytes, else at tier 11.
    """
    facts_cap = budget - FACTS_FLOOR_RESERVE
    model_bytes = sum(_bytes(b.strip()) for b in _fit_model(model, model_path)[0].values())

    def at(level: int, part: ModelPart = model) -> Composed:
        cap = facts_cap if level >= MAX_LEVEL else None
        return compose(part, doc, level=level, ref=ref, model_path=model_path, facts_cap=cap)

    def fitted(composed: Composed) -> _Fit:
        return _Fit(composed, _bytes(composed.text) - model_bytes, budget, model_bytes)

    def cut_generated(current: _Fit, min_room: int) -> _Fit | None:
        room = current.room
        if room < min_room:
            return None
        for _ in range(3):  # bounded: each retry removes the measured overshoot
            part = _cut_model(model, room, model_path)
            if part is None:
                return None
            composed = at(current.composed.level, part)
            over = _bytes(composed.text) - budget
            if over <= 0:
                return _Fit(
                    Composed(composed.text, composed.level, True),
                    current.facts,
                    budget,
                    0,
                )
            room -= over
        return None

    level = 0
    current = fitted(at(level))
    while current.size > budget and level < MAX_LEVEL:
        if generated and level == COLLAPSE_LEVEL:
            done = cut_generated(current, FACTS_FLOOR_RESERVE)
            if done is not None:
                return done
        level += 1
        current = fitted(at(level))
    if current.size > budget and generated:
        return cut_generated(current, 1) or current
    return current


def _defect(fit: _Fit, generated: bool) -> str:
    out = (
        f"facts alone are {fit.facts} bytes after every cut (cap {fit.budget}); this is a "
        "ccc defect, not the model part — file it"
    )
    return out if generated else out + "; relay with --facts-only"


def _room_refusal(fit: _Fit, overshoot: int = 0) -> str:
    room = min(fit.room - overshoot, MODEL_MAX_BYTES)
    return (
        f"the model part is {fit.model_bytes} bytes; beside the facts ({fit.facts} bytes at "
        f"the deepest cut) it may have at most {room} bytes — shorten it to ≤ {room}"
    )


def _cap_error(doc: HandoffDoc) -> bool:
    return any("the cap is" in e for e in doc.errors)


def _spill_order(facts: list[dict[str, Any]]) -> list[int]:
    """The order fact records leave the document for size (D2): every other kind before
    the decision briefs, those before the never-cut kinds, then the lowest priority (highest
    number) and the latest first."""

    def key(index: int) -> tuple[int, int, int]:
        fact = facts[index]
        kind = fact.get("kind")
        never_cut = kind in ("session", "last_reply", "tp_item", "shell", *_FLOOR_KINDS)
        rank = 2 if never_cut else int(kind == "decision_brief")
        return (rank, -int(fact.get("priority", 4)), -index)

    return sorted(range(len(facts)), key=key)


def _moved_brief(fact: dict[str, Any]) -> dict[str, Any]:
    """What stays in the document for the ``decision_brief`` record *fact* moved out."""
    fields = fact["fields"]
    left = {"question": fields.get("question"), "found": bool(fields.get("brief"))}
    return {**fact, "kind": BRIEF_MOVED, "fields": left}


def _rest_text(moved: list[dict[str, Any]], ref: str) -> str:
    """The facts-rest sidecar: the moved records, uncut, per section."""
    lines = _facts_lines({"facts": moved}, 0, ref)
    parts = [f"# Fact records moved out of the handoff for size ({ref})", ""]
    for title in REQUIRED_SECTIONS:
        if lines[title]:
            parts += [f"## {title}", "", *lines[title], ""]
    return "\n".join(parts).rstrip("\n") + "\n"


def _spill(  # pylint: disable=too-many-arguments
    model: ModelPart,
    doc: dict[str, Any],
    budget: int,
    *,
    ref: str,
    model_path: str,
    generated: bool,
) -> _Fit:
    """:func:`_fit`, and when every cut tier still overflows *budget*, the fewest lowest
    priority fact records (:func:`_spill_order`) move to ``Composed.rest`` (tp#2172 D2)
    instead of a refusal; the document names them in one warning line and keeps one line
    per moved decision brief (:func:`_moved_line`)."""
    kw = {"ref": ref, "model_path": model_path, "generated": generated}
    fit = _fit(model, doc, budget, **kw)  # type: ignore[arg-type]
    facts = list(doc.get("facts", []))
    if (fit.room > 0 and fit.size <= budget) or not facts:
        return fit
    order = _spill_order(facts)

    def moved_fit(count: int) -> _Fit:
        gone = set(order[:count])
        note = (
            f"{count} fact record(s) moved out for size to the facts-rest file named in the "
            f"preamble (each also: ccc continue-session facts {ref} -k <key>)"
        )
        kept = {
            **doc,
            "facts": [
                _moved_brief(f) if i in gone else f
                for i, f in enumerate(facts)
                if i not in gone or f.get("kind") == "decision_brief"
            ],
            "warnings": [*doc.get("warnings", []), note],
        }
        out = _fit(model, kept, budget, **kw)  # type: ignore[arg-type]
        rest = _rest_text([f for i, f in enumerate(facts) if i in gone], ref)
        out.composed = Composed(out.composed.text, out.composed.level, out.composed.model_cut, rest)
        return out

    low, high = 1, len(facts)  # binary search: the fewest moved records that fit
    best = moved_fit(high)  # all of them moved: the floor (still too big = the old refusal)
    while low < high:
        mid = (low + high) // 2
        trial = moved_fit(mid)
        if trial.room > 0 and trial.size <= budget:
            best, high = trial, mid
        else:
            low = mid + 1
    return best


def compose_checked(  # pylint: disable=too-many-arguments
    model: ModelPart,
    doc: dict[str, Any],
    *,
    ref: str,
    model_path: str,
    scrub_policy: str | None = None,
    generated: bool = False,
) -> tuple[HandoffDoc, Composed]:
    """Compose at the smallest cut tier that fits, :func:`validate` it, and re-fit once.

    *generated* (facts-only / capped): the model bodies are cut to what the facts leave, so
    the text always fits. When every cut tier still overflows, the fewest lowest-priority
    fact records move to ``Composed.rest`` (the facts-rest sidecar, tp#2172 D2) instead of a
    refusal; only a text that overflows with every record moved is still refused (a
    model-written part with the body bytes it may have, ``A`` ≤ :data:`MODEL_MAX_BYTES`;
    facts with their own message). When the scrubber lengthens the text past the cap, ONE more pass
    budgets for the measured growth (``budget - growth - 256``): two validate passes at most.
    """
    budget = MAX_BYTES - SCRUB_MARGIN
    kw = {"ref": ref, "model_path": model_path, "generated": generated}
    fit = _spill(model, doc, budget, **kw)  # type: ignore[arg-type]
    if fit.room <= 0 or (generated and fit.size > budget):
        return HandoffDoc(errors=[_defect(fit, generated)]), fit.composed
    result, scrubbed = _validated(fit.composed.text, scrub_policy)
    if result.ok or not _cap_error(result):
        return result, fit.composed
    growth = max(0, scrubbed - fit.size) if scrubbed >= 0 else 0
    fit = _spill(model, doc, budget - growth - 256, **kw)  # type: ignore[arg-type]
    if fit.room <= 0 or (generated and fit.size > fit.budget):
        return HandoffDoc(errors=[_defect(fit, generated)]), fit.composed
    if fit.size > fit.budget:
        return HandoffDoc(errors=[_room_refusal(fit)]), fit.composed
    result, scrubbed = _validated(fit.composed.text, scrub_policy)
    if not result.ok and _cap_error(result):
        overshoot = max(0, scrubbed - MAX_BYTES)
        if generated:
            result.errors.append(_defect(fit, generated))
        else:
            result.errors.append(_room_refusal(fit, overshoot + 256))
    return result, fit.composed
