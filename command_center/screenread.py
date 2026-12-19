#!/usr/bin/env python3
"""A read-only snapshot of a terminal screen's bottom lines, cell by cell (tp#1844).

:func:`command_center.terminal.iterm_screen_tail` fills a :class:`ScreenRead` from the iTerm2
Python API, :func:`from_vt` from a VT screen dump (Ghostty's ``write_screen_file``);
``tools/composer_probe.py`` writes one to a JSON fixture (masked, see
:func:`mask_char`) and the input-box parser reads it. Cells are per terminal COLUMN (built
with ``LineContents.string_at(x)`` / ``style_at(x)``), never by indexing the line's string,
whose character offsets drift from columns on wide characters and emoji.

Stdlib only.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position  # the direct-run shim comes first
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

#: Glyphs that draw the input box's frame; never masked.
RULE_GLYPHS = frozenset("─│╭╮╰╯")
#: Prompt / input-mode glyphs that open the box's first line; never masked.
PROMPT_GLYPHS = frozenset("❯>!#")
#: The box's horizontal rule glyph.
RULE = "─"


@dataclass(frozen=True)
class ScreenCell:
    """One terminal cell: its text (``""`` for an untouched or wide-char tail cell) and style.

    ``fg`` is a descriptor of the foreground colour: ``""`` (none set), ``"std:N"`` (a
    256-palette index), ``"rgb:rrggbb"`` or ``"alt:NAME"`` (iTerm's alternate colours).
    """

    ch: str
    faint: bool = False
    inverse: bool = False
    fg: str = ""


@dataclass(frozen=True)
class ScreenRead:
    """The bottom lines of a screen: ``cols`` wide, ``cursor`` = ``(x, y)`` into ``lines``.

    ``y == -1`` when the cursor lies above the lines kept.
    """

    cols: int
    cursor: tuple[int, int]
    lines: tuple[tuple[ScreenCell, ...], ...]


def line_text(cells: Sequence[ScreenCell]) -> str:
    """The cells' text joined (untouched cells read as ``""``)."""
    return "".join(c.ch for c in cells)


def is_full_rule(cells: Sequence[ScreenCell], cols: int) -> bool:
    """True when the line is only ``─`` (blanks allowed around it) at least ``cols - 2`` wide."""
    text = line_text(cells).strip()
    return bool(text) and set(text) == {RULE} and len(text) >= cols - 2


#: The rule with a session title drawn into it (Claude Code 2.1.322, a hook ``sessionTitle``
#: or ``/rename``): ``────…──── <title> ─`` — a long run of ``─``, one blank, the title, one
#: blank, a short ``─`` tail (one cell observed; up to three accepted).
_TITLED_RULE = re.compile(rf"^{RULE}{{2,}} (\S(?:.*\S)?) {RULE}{{1,3}}$")


def is_titled_rule(cells: Sequence[ScreenCell], cols: int) -> bool:
    """True when the line is a rule carrying a session title (:data:`_TITLED_RULE`), at least
    ``cols - 2`` wide.

    The shape alone is not enough to tell a rule from a transcript line of ``─`` plus words:
    :func:`rule_rows` accepts it only as the top rule right above the box (see there).
    """
    text = line_text(cells).strip()
    return len(text) >= cols - 2 and _TITLED_RULE.match(text) is not None


def _opens_with_prompt_glyph(cells: Sequence[ScreenCell]) -> bool:
    """True when the line's first non-blank cell is a prompt / input-mode glyph."""
    for cell in cells:
        if all(c.isspace() or c == "\x00" for c in cell.ch):
            continue
        return cell.ch in PROMPT_GLYPHS
    return False


def rule_rows(read: ScreenRead) -> list[int]:
    """Indices of the full-width rule lines, top to bottom.

    A plain rule (:func:`is_full_rule`) counts anywhere. A titled rule (:func:`is_titled_rule`)
    counts only as the input box's TOP rule: it must be the first rule-shaped line above the
    last plain rule (the box's bottom rule, which never carries a title) and the line right
    under it must open with a prompt glyph. A ``─``-plus-words line in the transcript sits
    above the box's own top rule and is never reached; one inside a draft taller than the
    screen is not followed by a prompt glyph.
    """
    rows = [i for i, cells in enumerate(read.lines) if is_full_rule(cells, read.cols)]
    if not rows:
        return rows
    for y in range(rows[-1] - 1, -1, -1):
        cells = read.lines[y]
        if is_full_rule(cells, read.cols):
            break
        if is_titled_rule(cells, read.cols):
            if y + 1 < rows[-1] and _opens_with_prompt_glyph(read.lines[y + 1]):
                rows.insert(len(rows) - 1, y)
            break
    return rows


#: The ASCII prompt/mode glyphs are kept only in the first columns of a line (where the box
#: draws its glyph); elsewhere they are ordinary punctuation and masked.
GLYPH_COLUMNS = 2


def mask_char(ch: str, x: int = 0) -> str:
    """Mask one cell's text: rule/glyph cells and blanks stay, every other character goes.

    Letters become ``a``, digits ``9``, anything else (punctuation, symbols, emoji) ``x``;
    a multi-code-point cell masks each code point. ``❯`` and the frame glyphs stay in any
    column, ``> ! #`` only in column ``x < GLYPH_COLUMNS``.
    """
    if ch in RULE_GLYPHS or ch == "❯" or (ch in PROMPT_GLYPHS and x < GLYPH_COLUMNS):
        return ch
    out = []
    for c in ch:
        if c.isspace() or c == "\x00":  # iTerm reports a cell Ink skipped over as NUL
            out.append(c)
        elif c.isalpha():
            out.append("a")
        elif c.isdigit():
            out.append("9")
        else:
            out.append("x")
    return "".join(out)


def masked(read: ScreenRead) -> ScreenRead:
    """*read* with every cell's text masked (styles and geometry kept)."""
    lines = tuple(
        tuple(ScreenCell(mask_char(c.ch, x), c.faint, c.inverse, c.fg) for x, c in enumerate(cells))
        for cells in read.lines
    )
    return ScreenRead(read.cols, read.cursor, lines)


def tail_from_top_rule(read: ScreenRead, above: int, fallback: int = 20) -> ScreenRead:
    """Keep the lines from *above* rows over the top box rule downward.

    The top rule is the second-to-last full-width rule; without such a pair only the bottom
    *fallback* lines are kept. The cursor's ``y`` is re-based (``-1`` when cut off).
    """
    rows = rule_rows(read)
    if len(rows) >= 2:
        start = max(0, rows[-2] - max(0, above))
    else:
        start = max(0, len(read.lines) - fallback)
    x, y = read.cursor
    new_y = y - start if 0 <= y - start < len(read.lines) - start else -1
    return ScreenRead(read.cols, (x, new_y), read.lines[start:])


def _runs(values: Iterable[str]) -> list[list[Any]]:
    out: list[list[Any]] = []
    for v in values:
        if out and out[-1][0] == v:
            out[-1][1] += 1
        else:
            out.append([v, 1])
    return out


def _flags(values: Iterable[bool]) -> str:
    return "".join("1" if v else "0" for v in values)


def to_json(read: ScreenRead, cc_version: str = "unknown") -> dict[str, Any]:
    """The fixture form: per line ``text`` (one string per cell), ``faint`` / ``inverse``
    (``0``/``1`` per cell) and ``fg`` (``[descriptor, run length]`` runs)."""
    return {
        "cc_version": cc_version,
        "cols": read.cols,
        "cursor": [read.cursor[0], read.cursor[1]],
        "lines": [
            {
                "text": [c.ch for c in cells],
                "faint": _flags(c.faint for c in cells),
                "inverse": _flags(c.inverse for c in cells),
                "fg": _runs(c.fg for c in cells),
            }
            for cells in read.lines
        ],
    }


def from_json(data: dict[str, Any]) -> ScreenRead:
    """Inverse of :func:`to_json`."""
    lines = []
    for row in data["lines"]:
        texts = list(row["text"])
        fgs = [str(desc) for desc, n in row.get("fg", []) for _ in range(int(n))]
        faint = row.get("faint", "")
        inverse = row.get("inverse", "")
        cells = tuple(
            ScreenCell(
                ch=str(t),
                faint=i < len(faint) and faint[i] == "1",
                inverse=i < len(inverse) and inverse[i] == "1",
                fg=fgs[i] if i < len(fgs) else "",
            )
            for i, t in enumerate(texts)
        )
        lines.append(cells)
    cx, cy = data.get("cursor", [0, -1])
    return ScreenRead(int(data["cols"]), (int(cx), int(cy)), tuple(lines))


# --------------------------------------------------------------------------- #
# A VT screen dump (Ghostty ``write_screen_file:copy,vt``, tp#3467 B9)
# --------------------------------------------------------------------------- #
_ESC = "\x1b"
#: String-type escapes (OSC, DCS, SOS, PM, APC): their payload runs to BEL or ST.
_STRING_ESCAPES = frozenset("]PX^_")
#: A CSI parameter string that opens with one of these is private (``ESC[>4;2m`` is
#: xterm's modifyOtherKeys, not SGR).
_PRIVATE_CSI = frozenset("<=>?")


def _sgr(params: str, faint: bool, inverse: bool) -> tuple[bool, bool]:
    """``(faint, inverse)`` after the SGR *params*; colours are skipped, never parsed.

    ``ValueError`` on a parameter that is not a number (fail typed: the caller treats the
    whole screen as unreadable).
    """
    tokens = params.split(";") if params else ["0"]
    k = 0
    while k < len(tokens):
        token = tokens[k]
        k += 1
        if ":" in token:  # ``38:2::r:g:b`` carries its whole colour in one token
            continue
        code = int(token) if token else 0
        if code in (38, 48, 58):  # ``38;5;n`` / ``38;2;r;g;b``
            mode = tokens[k] if k < len(tokens) else ""
            k += {"5": 2, "2": 4}.get(mode, 0)
        elif code == 0:
            faint = inverse = False
        elif code in (2, 22):
            faint = code == 2
        elif code in (7, 27):
            inverse = code == 7
    return faint, inverse


def _escape_end(text: str, i: int) -> tuple[int, str, str]:
    """``(end, final, params)`` of the escape sequence at ``text[i]`` (an ESC).

    *final* is the CSI final byte (``""`` for anything that is not a CSI), *params* its
    parameter string. ``ValueError`` on a sequence the dump cuts off.
    """
    nxt = text[i + 1] if i + 1 < len(text) else ""
    if nxt == "[":
        j = i + 2
        while j < len(text) and not "\x40" <= text[j] <= "\x7e":
            j += 1
        if j >= len(text):
            raise ValueError("unterminated CSI")
        return j + 1, text[j], text[i + 2 : j]
    if nxt in _STRING_ESCAPES and nxt:
        j = i + 2
        while j < len(text):
            if text[j] == "\x07":
                return j + 1, "", ""
            if text[j] == _ESC and text[j + 1 : j + 2] == "\\":
                return j + 2, "", ""
            j += 1
        raise ValueError("unterminated string escape")
    return min(i + 2, len(text)), "", ""


def _vt_logical_lines(text: str) -> list[list[ScreenCell]]:
    """The dump's logical lines as cells (wide characters take two, the second ``""``)."""
    lines: list[list[ScreenCell]] = [[]]
    faint = inverse = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == _ESC:
            i, final, params = _escape_end(text, i)
            if final == "m" and not (params[:1] and params[0] in _PRIVATE_CSI):
                faint, inverse = _sgr(params, faint, inverse)
            continue
        i += 1
        if ch == "\n":
            lines.append([])
        elif ch == "\t":
            lines[-1].extend(ScreenCell(" ", faint, inverse) for _ in range(8 - len(lines[-1]) % 8))
        elif ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F:
            continue  # CR of the CRLF line ends, BEL, …
        elif unicodedata.combining(ch) and lines[-1]:
            last = lines[-1][-1]
            lines[-1][-1] = ScreenCell(last.ch + ch, last.faint, last.inverse, last.fg)
        else:
            lines[-1].append(ScreenCell(ch, faint, inverse))
            if unicodedata.east_asian_width(ch) in ("W", "F"):
                lines[-1].append(ScreenCell("", faint, inverse))
    return lines


def _substitute_cursor(lines: Sequence[Sequence[ScreenCell]]) -> tuple[int, int]:
    """Where Ink's cursor sits on a dim placeholder, for a dump that has no cursor.

    The bottom-most cell that is inverse and followed on its line by at least one faint
    non-blank cell and nothing but faint or blank cells (``composer._count_line`` skips the
    cursor cell exactly there). ``(-1, -1)`` when no line has one: every inverse cell then
    counts as content, which can only turn an empty box into a refusal.
    """
    for y in range(len(lines) - 1, -1, -1):
        cells = lines[y]
        for x, cell in enumerate(cells):
            if not cell.inverse:
                continue
            rest = cells[x + 1 :]
            blank = [all(c.isspace() or c == "\x00" for c in r.ch) for r in rest]
            if any(r.faint and not b for r, b in zip(rest, blank, strict=True)) and all(
                r.faint or b for r, b in zip(rest, blank, strict=True)
            ):
                return x, y
    return -1, -1


def from_vt(text: str, rows: int, cols: int) -> ScreenRead:
    """A :class:`ScreenRead` from a VT screen dump (SGR kept, no cursor position).

    The dump holds LOGICAL lines (CRLF ends, soft-wrapped rows joined): each is re-wrapped
    at *cols*; trailing blank rows go, the bottom *rows* rows stay. Faint (SGR 2/22) and
    inverse (SGR 7/27) are tracked through resets; colours, OSC/DCS strings and every
    other escape are skipped. The cursor is :func:`_substitute_cursor`'s. ``ValueError``
    on a bad size or a dump the parser cannot follow.
    """
    if rows <= 0 or cols <= 0:
        raise ValueError(f"bad terminal size {rows}x{cols}")
    wrapped: list[tuple[ScreenCell, ...]] = []
    for line in _vt_logical_lines(text):
        if not line:
            wrapped.append(())
        for start in range(0, len(line), cols):
            wrapped.append(tuple(line[start : start + cols]))
    while wrapped and all(all(c.isspace() for c in cell.ch) for cell in wrapped[-1]):
        wrapped.pop()
    kept = [row + (ScreenCell(""),) * (cols - len(row)) for row in wrapped[-rows:]]
    return ScreenRead(cols, _substitute_cursor(kept), tuple(kept))
