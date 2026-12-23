"""Quota oracle: the quota report bars, opencode ids and renewal urgency."""

from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from quotastub import NOW, _agy_snapshot, _quota_args

from command_center import quota, usage


@pytest.fixture(autouse=True)
def _pin_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test gets its own app home, so no real snapshot is read or written."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    (tmp_path / "claude-home" / "command-center").mkdir(parents=True, exist_ok=True)


def test_quota_report_draws_a_session_and_week_bar(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row gets both bars, with the percentage embossed inside them."""
    from command_center import cli

    _agy_snapshot(gemini_pct=40.0, third_party_pct=0.0)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert cli.cmd_quota(_quota_args()) == 0
    out = capsys.readouterr().out
    assert "session" in out and "week" in out
    # Antigravity meters ONE weekly allowance per row and no session at all, so each row
    # draws a single spanning bar rather than leaving a permanently empty session cell.
    agy_row = next(line for line in out.splitlines() if " agy " in line)
    # One bar: the glyph runs are split only by the embossed `weekly` label, never by the
    # gap between two cells, so the whole width is a single allowance.
    assert "weekly" in agy_row
    assert re.sub(r"[░█]+", "#", agy_row).count("#") <= 2, agy_row
    assert "40%" in agy_row  # its weekly bucket, figure embossed inside the bar
    # The bar's window is NOT repeated in the textual column, and the OTHER allowance is
    # a row of its own now, so nothing trails the bars at all.
    assert "geminiweek" not in agy_row
    assert "claudegptweek" not in agy_row
    gpt_row = next(line for line in out.splitlines() if " agy-gpt " in line)
    assert "weekly" in gpt_row
    # An untouched bucket: track glyphs the full span, broken only by its own label.
    track = "".join(re.findall(r"[░█]+|weekly", gpt_row))
    assert track == "░" * 9 + "weekly" + "░" * 10, track


def test_quota_report_gives_copilot_one_bar_across_both_columns(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copilot's budget is one month-long allowance, not a session/week pair.

    Squeezing it into the week cell and leaving session blank would describe a provider
    with two horizons; the row is drawn with one bar spanning both instead — and it still
    spans when the seat is blocked before any meter was read.
    """
    from command_center import cli

    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert cli.cmd_quota(_quota_args()) == 0
    row = next(line for line in capsys.readouterr().out.splitlines() if " copilot " in line)
    # ONE run of bar glyphs, the width of both cells plus the space between them —
    # a two-cell row would show two runs separated by a space.
    assert "░" * (cli._BAR_SPAN_WIDTH - 2) + "0%" in row
    assert len(re.findall(r"[░█]+", row)) == 1, row


def test_quota_report_header_lines_up_with_its_rows(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The header and the rows are built from the same widths, so columns cannot drift.

    Regression: the header spent `width + 2` columns on the provider name while each row
    spent `cell_len(mark) + 1 + width`, so every column sat one place to the left of its
    heading.
    """
    from rich.cells import cell_len

    from command_center import cli

    _agy_snapshot(gemini_pct=40.0, third_party_pct=0.0)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert cli.cmd_quota(_quota_args()) == 0
    lines = capsys.readouterr().out.splitlines()
    header = lines[0]
    # A rule separates the header from the body.
    assert set(lines[1].strip()) == {"─"}, lines[1]
    rows = [ln for ln in lines[2:] if ln.startswith("  ")]
    assert rows, lines

    def at_column(text: str, col: int) -> str:
        """The character occupying display column *col*.

        Rows carry double-width marks, so a character index is not a column index. Rows
        are right-stripped, so a column past the end reads as the blank it would be.
        """
        seen = 0
        for ch in text:
            if seen == col:
                return ch
            seen += cell_len(ch)
        return " "

    spanning = (" copilot ", " agy ", " agy-gpt ", " opencode-free ", " opencode-priv ", " muse ")
    for label in ("state", "data age", "session", "week", "renew"):
        col = cell_len(header[: header.index(label)])
        for row in rows:
            # A single-allowance provider draws ONE bar across session+week by design,
            # so those rows legitimately have no field boundary at the `week` heading.
            if label == "week" and any(name in row for name in spanning):
                continue
            # A heading sits at the first column of its field, so the column before it is
            # the separator space on every row.
            assert at_column(row, col - 1) == " ", (label, row)
            # …and the field itself is non-empty on EVERY row: `renew` states a dash when
            # a row has no renewing allowance, so no column here is ever legitimately
            # blank (the old `unblocks` field was, which is what hid drift in it).
            assert at_column(row, col) != " ", (label, row)


def test_quota_report_no_bars_flag_restores_the_plain_columns(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import cli

    _agy_snapshot(gemini_pct=40.0, third_party_pct=0.0)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert cli.cmd_quota(_quota_args(no_bars=True)) == 0
    out = capsys.readouterr().out
    assert "session" not in out.splitlines()[0]
    assert "█" not in out and "░" not in out
    # With no bars drawn, every window is back in the textual column.
    assert "geminiweek 40%" in out


# ── a blocked row still carries what the meter measured ──────────────────────
#
# The cooldown store decides the VERDICT — that is its whole job. It must not decide what
# the row knows: `ccc quota` drew empty 0% bars for a seat whose weekly window the TUI
# card beside it showed at 100%, because every cooldown path returned before reading the
# snapshot. A row and a card must never disagree about what was measured.


def test_blocked_claude_row_still_reports_its_windows() -> None:
    usage.write_usage(
        {
            "five_hour": {"used_percentage": 12, "resets_at": NOW + 3600},
            "seven_day": {"used_percentage": 100, "resets_at": NOW + 86400},
        },
        account="private",
        now=NOW,
    )
    quota.record_block(
        "claude:private", blocked_until=NOW + 7200, reason="rate-limit halt", observed_at=NOW
    )
    row = quota._claude_quota("private", NOW, quota.read_cooldowns(NOW))
    assert row.state == quota.BLOCKED
    assert row.source == "cooldown"  # the verdict is still the entry's
    assert row.reason == "rate-limit halt"
    # …and the meter travels with it.
    assert row.windows["seven_day"].used_pct == 100.0
    assert row.windows["five_hour"].used_pct == 12.0
    # The BLOCKING signal stays the rejection, not a window — a cooldown is not a meter
    # reading and its reset is the entry's deadline.
    assert row.blocked_by == "observed-rejection"
    assert row.resets_at == NOW + 7200


def test_blocked_copilot_row_still_reports_its_credit_window() -> None:
    usage._write_copilot_usage(
        usage.CopilotUsage(
            captured_at=NOW,
            year=2026,
            month=9,
            sku="AI Credits",
            unit="AI credits",
            quantity=1500.0,
            gross=0.0,
            net=0.0,
            credit_quota=1500,
            credits_used=1500.0,
            premium_reset_at=NOW + 86400,
            quota_source="api",
        )
    )
    quota.record_block("copilot", blocked_until=NOW + 7200, reason="429", observed_at=NOW)
    row = quota._copilot_quota(NOW, quota.read_cooldowns(NOW))
    assert row.state == quota.BLOCKED
    assert row.windows["credits"].used_pct == 100.0


def test_a_guessed_denominator_is_shown_but_never_blocks() -> None:
    """The safety rule is about the VERDICT, not about hiding the figure.

    A configured `copilot_credit_quota` has been observed at 2x the real entitlement, so
    it may not establish exhaustion — but the card draws it, so the row must show it too.
    """
    usage._write_copilot_usage(
        usage.CopilotUsage(
            captured_at=NOW,
            year=2026,
            month=9,
            sku="AI Credits",
            unit="AI credits",
            quantity=1500.0,
            gross=0.0,
            net=0.0,
            credit_quota=1500,
            credits_used=1500.0,
            premium_reset_at=NOW + 86400,
            quota_source="config",
        )
    )
    row = quota._copilot_quota(NOW, {})
    assert row.state == quota.UNKNOWN
    assert row.windows["credits"].used_pct == 100.0


# ── OpenCode Zen (free / priv) ───────────────────────────────────────────────
#
# The behaviour worth guarding: Zen publishes NO meter (researched, not assumed — every
# usage/billing endpoint 404s and the Go one is 403 without a subscription), so neither
# row may claim proven headroom from a measurement nobody could take. The paid rung is a
# prepaid WALLET reconstructed from a human's console reading plus this machine's spend,
# and it never renews. The free rung's only meter is asking it.


def _opencode_db(path: Path, messages: list[dict], table: str = "message") -> None:
    """Write a miniature opencode store: one row per *messages* entry, ms timestamps."""
    import sqlite3

    con = sqlite3.connect(path)
    con.execute(
        f"create table {table} (id text primary key, session_id text, "  # noqa: S608
        "time_created integer, time_updated integer, data text)"
    )
    for index, message in enumerate(messages):
        con.execute(
            f"insert into {table} values (?,?,?,?,?)",  # noqa: S608
            (
                f"m{index}",
                "s1",
                int(message.pop("at", NOW)) * 1000,
                int(NOW) * 1000,
                json.dumps(message),
            ),
        )
    con.commit()
    con.close()


def _zen(cost: float, model: str = "glm-5.3-flash", at: int = NOW) -> dict:
    return {
        "role": "assistant",
        "providerID": "opencode",
        "modelID": model,
        "cost": cost,
        "at": at,
    }


def _opencode_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, messages: list[dict], **kw: str
) -> Path:
    path = tmp_path / "opencode.db"
    _opencode_db(path, messages, **kw)
    monkeypatch.setenv(usage._OPENCODE_DB_ENV, str(path))
    return path


def _opencode_rows(now: int = NOW, cooldowns: dict | None = None) -> dict[str, quota.ProviderQuota]:
    return {row.id: row for row in quota._opencode_quotas(now, cooldowns or {})}


def _wallet(monkeypatch: pytest.MonkeyPatch, usd: float, **over: object) -> None:
    """Pin the wallet size (and any other knob) without writing the user's config file."""
    from command_center import config

    live = config.load_config()
    pinned = replace(live, opencode_credit_usd=usd, **over)  # type: ignore[arg-type]
    monkeypatch.setattr(config, "load_config", lambda: pinned)


def test_opencode_ids_round_trip_and_name_their_shell_commands() -> None:
    """A user must be able to paste either spelling back, and see how to open the rung."""
    from command_center import config

    for pid, shown, command in (
        (
            "opencode:free",
            "opencode-free",
            f"opencode -m opencode/{config.load_config().opencode_free_model}",
        ),
        ("opencode:priv", "opencode-priv", "opencode"),
    ):
        assert quota.display_id(pid) == shown
        assert quota.canonical_id(shown) == pid
        assert quota.canonical_id(pid) == pid  # already canonical passes through
        assert quota.seat_command(pid) == command


def test_opencode_without_a_store_is_unknown_not_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store we cannot read is a measurement failure — both rungs stay runnable."""
    monkeypatch.setenv(usage._OPENCODE_DB_ENV, str(tmp_path / "absent.db"))
    rows = _opencode_rows()
    assert set(rows) == {"opencode:free", "opencode:priv"}
    for row in rows.values():
        assert row.state == quota.UNKNOWN
        assert row.windows == {}


def test_the_wallet_is_an_anchor_plus_a_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """$20 loaded, $15 read off the console, $2 spent here since → $13 left, 35 % used."""
    _opencode_store(tmp_path, monkeypatch, [_zen(5.0, at=NOW - 86400), _zen(2.0, at=NOW + 60)])
    _wallet(monkeypatch, 20.0)
    usage.record_opencode_credit(15.0, NOW)
    priv = _opencode_rows(now=NOW + 120)["opencode:priv"]
    assert priv.windows["wallet"].used_pct == pytest.approx(35.0)  # (20 - 13) / 20
    assert "≈$13.00 of $20.00 left" in priv.reason
    assert "$2.00 spent here since" in priv.reason
    # Spend from BEFORE the reading is already inside the number the human read.
    assert "$5.00" not in priv.reason


def test_a_wallet_does_not_renew(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It refills when money is added, never on a clock — so it has no reset instant."""
    from command_center import cli

    _opencode_store(tmp_path, monkeypatch, [_zen(1.0)])
    _wallet(monkeypatch, 20.0)
    usage.record_opencode_credit(15.0, NOW)
    priv = _opencode_rows()["opencode:priv"]
    assert priv.windows["wallet"].resets_at == 0
    assert "wallet" not in cli._RENEW_WINDOWS
    assert cli._quota_renew(quota._provider_dict(priv), NOW) == ("—", 0, "")


def test_without_an_anchor_the_row_states_a_lower_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local spend cannot see other machines, so it can only floor what has been used."""
    _opencode_store(tmp_path, monkeypatch, [_zen(3.0), _zen(1.0)])
    _wallet(monkeypatch, 20.0)
    priv = _opencode_rows()["opencode:priv"]
    assert "≤$16.00 of $20.00 left" in priv.reason
    assert "LOWER bound" in priv.reason
    assert priv.windows["wallet"].used_pct == pytest.approx(20.0)


def test_no_wallet_configured_means_no_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A spend figure with no denominator is prose, not a percentage."""
    _opencode_store(tmp_path, monkeypatch, [_zen(3.5), _zen(1.5)])
    _wallet(monkeypatch, 0.0)
    priv = _opencode_rows()["opencode:priv"]
    assert priv.windows == {}
    assert priv.state == quota.UNKNOWN
    assert "$5.00 spent here all-time" in priv.reason


def test_only_an_empty_wallet_blocks_the_paid_rung(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconstructed headroom cannot prove availability; an empty wallet does prove a block."""
    _opencode_store(tmp_path, monkeypatch, [_zen(4.0, at=NOW + 60)])
    _wallet(monkeypatch, 20.0)
    usage.record_opencode_credit(10.0, NOW)
    assert _opencode_rows(now=NOW + 120)["opencode:priv"].state == quota.UNKNOWN

    usage.record_opencode_credit(3.0, NOW)  # …and now the delta exceeds what was left
    empty = _opencode_rows(now=NOW + 120)["opencode:priv"]
    assert empty.state == quota.BLOCKED
    assert empty.blocked_by == "wallet"
    assert "wallet empty" in empty.reason


def test_spend_is_summed_per_message_not_per_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that ends on a free model still owes what its paid messages cost.

    `session.cost` would attribute the whole session to its LAST model and its LAST
    activity — so one resumed conversation could move months of spend into today.
    """
    _opencode_store(
        tmp_path,
        monkeypatch,
        [
            _zen(2.0, "gpt-5.4"),
            _zen(0.0, "muse-spark-1.3-free"),
            {"role": "user", "content": "hi", "at": NOW},
            {"role": "assistant", "providerID": "github-copilot", "cost": 9.0, "at": NOW},
        ],
    )
    snap = usage.fetch_opencode_usage(NOW)
    assert snap is not None
    assert snap.paid_usd_total == pytest.approx(2.0)  # not 11.0 — copilot is not Zen
    assert snap.free_messages == 1


def test_an_unrecognised_payload_is_unknown_not_zero_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a schema migration, summing a field that is gone would report $0.00 surely."""
    _opencode_store(tmp_path, monkeypatch, [{"kind": "assistant", "price": 4.0, "at": NOW}])
    assert usage.fetch_opencode_usage(NOW) is None
    _wallet(monkeypatch, 20.0)
    assert _opencode_rows()["opencode:priv"].state == quota.UNKNOWN


def test_a_table_rename_is_followed_not_reported_as_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store has migrated before; the reader picks the table that has the rows."""
    path = tmp_path / "opencode.db"
    _opencode_db(path, [], table="message")  # the old, now-empty table
    _opencode_db(path, [_zen(7.0)], table="session_message")
    monkeypatch.setenv(usage._OPENCODE_DB_ENV, str(path))
    snap = usage.fetch_opencode_usage(NOW)
    assert snap is not None and snap.paid_usd_total == pytest.approx(7.0)


def test_a_store_with_no_known_table_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    path = tmp_path / "opencode.db"
    sqlite3.connect(path).execute("create table something_else (id text)")
    monkeypatch.setenv(usage._OPENCODE_DB_ENV, str(path))
    assert usage.fetch_opencode_usage(NOW) is None


def test_the_free_row_is_whatever_the_last_probe_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A served request is the ONE thing that can prove an unmetered rung is up."""
    _opencode_store(tmp_path, monkeypatch, [_zen(0.0, "muse-spark-1.3-free")])
    _wallet(monkeypatch, 20.0)

    free = _opencode_rows()["opencode:free"]
    assert free.state == quota.UNKNOWN and "ccc quota -P" in free.reason

    usage.record_opencode_probe(True, "", NOW)
    served = _opencode_rows()["opencode:free"]
    assert served.state == quota.AVAILABLE
    assert served.windows == {}  # proof of service is not a percentage

    usage.record_opencode_probe(False, "Rate limit exceeded. Please try again later.", NOW)
    refused = _opencode_rows()["opencode:free"]
    assert refused.state == quota.BLOCKED
    assert refused.blocked_by == "free-tier"
    assert "Rate limit exceeded" in refused.reason
    # No invented deadline: Zen states none, and the row says where a real one comes from.
    assert refused.resets_at == 0
    assert "ccc quota -m opencode-free" in refused.reason


def test_a_stale_probe_decides_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The free tier turns over within hours; yesterday's answer is not today's."""
    _opencode_store(tmp_path, monkeypatch, [_zen(0.0)])
    _wallet(monkeypatch, 20.0, opencode_probe_ttl_sec=3600)
    usage.record_opencode_probe(False, "Rate limit exceeded", NOW - 2 * 3600)
    free = _opencode_rows()["opencode:free"]
    assert free.state == quota.UNKNOWN
    assert "stale" in free.reason


def test_a_cooldown_outranks_both_opencode_readings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ccc quota -m opencode-free -U …` is how the TUI's countdown gets into the table."""
    _opencode_store(tmp_path, monkeypatch, [_zen(1.0)])
    _wallet(monkeypatch, 20.0)
    usage.record_opencode_probe(True, "", NOW)  # …the probe says the tier is up
    quota.record_block(
        "opencode:free", blocked_until=NOW + 9 * 3600, reason="free usage exceeded", observed_at=NOW
    )
    rows = _opencode_rows(cooldowns=quota.read_cooldowns(NOW))
    assert rows["opencode:free"].state == quota.BLOCKED
    assert rows["opencode:free"].source == "cooldown"
    assert rows["opencode:free"].resets_at == NOW + 9 * 3600
    assert rows["opencode:free"].account == "free"  # the seat label survives the override
    assert rows["opencode:priv"].state == quota.UNKNOWN  # untouched


def test_a_stale_wallet_reading_cannot_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """A day-old reading of an empty wallet was taken before today's top-up could land."""
    aged = usage.OpencodeUsage(
        captured_at=NOW - 2 * 86400,
        paid_usd_total=50.0,
        paid_usd_since_credit=50.0,
        free_messages=0,
        credit=usage.OpencodeCredit(usd=1.0, at=NOW - 3 * 86400),
    )
    monkeypatch.setattr(usage, "read_opencode_usage", lambda *_a, **_k: aged)
    _wallet(monkeypatch, 20.0)
    priv = _opencode_rows()["opencode:priv"]
    assert priv.windows["wallet"].stale is True
    assert priv.state == quota.UNKNOWN


@pytest.mark.parametrize(
    ("chunk", "expected"),
    [
        ('level=ERROR error.error="AI_APICallError: Rate limit exceeded. Try later."', False),
        ("Free usage exceeded, subscribe to Go", False),
        ("\x1b[0m\n> build · deepseek-v4.1-flash-free\n", None),
        ("timestamp=2026-09-19T14:20:20.764Z level=INFO message=started", None),
        ("hallo", True),
    ],
)
def test_the_probe_reads_a_verdict_out_of_the_cli_stream(chunk: str, expected: bool | None) -> None:
    """Served, refused, or not yet decisive — the three answers, off partial output.

    The probe streams because a spent tier makes `opencode run` retry rather than fail:
    it must decide on the first line that says something, not on the exit code.
    """
    verdict = usage._opencode_probe_verdict(chunk)
    assert (verdict[0] if verdict else None) is expected


# ── the report's renew field ─────────────────────────────────────────────────
#
# One field per row answering "by when must I spend this?". It REPLACED the old
# `unblocks` field rather than joining it, so the deadline of a blocked row and the
# renewal of its allowance can no longer be printed as two separate facts when they are
# the same instant — which is the case for every window that blocks by being full.


def _renew_of(prov: dict, now: int = NOW) -> tuple[str, int, str]:
    from command_center import cli

    return cli._quota_renew(prov, now)


def _window(name: str, resets_in: int, pct: float = 10.0) -> dict:
    return {"windows": {name: {"used_pct": pct, "resets_at": NOW + resets_in}}}


@pytest.mark.parametrize(
    ("resets_in", "color"),
    [
        (3600, "\033[31m"),  # under a day: red, spend it today
        (86400 - 1, "\033[31m"),
        (86400, "\033[38;5;208m"),  # exactly a day is no longer "today"
        (2 * 86400 - 1, "\033[38;5;208m"),
        (2 * 86400, "\033[32m"),  # exactly two days is calm
        (9 * 86400, "\033[32m"),
    ],
)
def test_renew_urgency_boundaries(resets_in: int, color: str) -> None:
    """The colour boundaries are AT 24 h and 48 h, not near them."""
    text, at, shown = _renew_of(_window("seven_day", resets_in))
    assert shown == color
    assert at == NOW + resets_in
    assert text.startswith("renew ")


def test_a_used_up_quota_keeps_the_date_but_loses_the_colour() -> None:
    """Red means "spend this". A quota you have already spent has nothing to spend.

    The date still matters — it is when the rung comes back — but colouring it would
    shout about the one thing the reader cannot act on, and would drown out the rows that
    really do have allowance about to expire.
    """
    full = {
        "state": "blocked",
        "windows": {"seven_day": {"used_pct": 100.0, "resets_at": NOW + 3600}},
    }
    text, at, color = _renew_of(full)
    assert (text, at) == ("renew 1h 0m", NOW + 3600)
    assert color == ""
    # …and the same row while merely NEARLY spent: past quota's own "risky" line there
    # is too little left to be worth a warning.
    nearly = {"windows": {"seven_day": {"used_pct": 95.0, "resets_at": NOW + 3600}}}
    assert _renew_of(nearly)[2] == ""
    assert _renew_of({"windows": {"seven_day": {"used_pct": 89.0, "resets_at": NOW + 3600}}})[
        2
    ] == ("\033[31m")


def test_a_blocked_row_states_when_it_comes_back_even_with_no_window() -> None:
    """The free tier's refusal carries a deadline but no meter — the field still shows it."""
    held = {"state": "blocked", "resets_at": NOW + 9 * 3600, "windows": {}}
    text, at, color = _renew_of(held)
    assert (text, at) == ("renew 9h 0m", NOW + 9 * 3600)
    assert color == ""


def test_renew_ignores_the_session_window() -> None:
    """A 5-hour window renews all day; it is not the allowance you plan around."""
    assert _renew_of(_window("five_hour", 3600)) == ("—", 0, "")


def test_renew_prefers_the_longest_horizon() -> None:
    """A row with both states its WEEKLY renewal, never its session one."""
    prov = {
        "windows": {
            "five_hour": {"used_pct": 0.0, "resets_at": NOW + 600},
            "seven_day": {"used_pct": 0.0, "resets_at": NOW + 3 * 86400},
        }
    }
    text, at, _color = _renew_of(prov)
    assert (text, at) == ("renew 3d 0h", NOW + 3 * 86400)


def test_a_past_reset_is_a_dash_not_a_countdown_to_yesterday() -> None:
    """A stale window's reset already happened; `renew 0m` would invite a pointless wait."""
    assert _renew_of(_window("seven_day", -3600)) == ("—", 0, "")


def test_a_second_allowance_states_its_own_renewal() -> None:
    """A window with no bar has its own deadline; the single renew field cannot speak for it."""
    from command_center import cli

    same = {"used_pct": 13.0, "resets_at": NOW + 3 * 86400}
    assert cli._window_renew(same, NOW + 3 * 86400, NOW) == ""  # same event, stays quiet
    assert cli._window_renew(same, NOW + 3 * 86400 + 600, NOW) == ""  # within the hour
    assert cli._window_renew(same, NOW + 6 * 86400, NOW) == " (renew 3d 0h)"


def test_the_report_states_a_renewal_for_every_row(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row carries the field — a dash where there is nothing to renew."""
    from command_center import cli

    _agy_snapshot(gemini_pct=40.0, third_party_pct=0.0)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert cli.cmd_quota(_quota_args()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "renew" in lines[0] and "unblocks" not in lines[0]
    rows = [ln for ln in lines[2:] if ln.startswith("  ")]
    assert rows
    for row in rows:
        assert "renew " in row or "—" in row, row
    # Its weekly bucket, stated as a span. The fixture's clock is not the report's, so
    # the SHAPE is what matters: a field that always says "—" would pass a laxer check.
    agy_row = next(ln for ln in rows if " agy " in ln)
    assert re.search(r"renew \d+d \d+h", agy_row), agy_row


def test_a_full_window_states_its_reset_once(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exhausted bar no longer embosses a reset the renew field already prints."""
    from command_center import cli

    _agy_snapshot(gemini_pct=100.0, third_party_pct=0.0)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert cli.cmd_quota(_quota_args()) == 0
    row = next(
        line for line in capsys.readouterr().out.splitlines() if line.startswith("  ⛔ agy ")
    )
    assert "resets" not in row  # the bar's old embossed label is gone
    assert row.count("renew") == 1
    assert "unblocks" not in row  # the block and the renewal are the same instant


def test_a_deadline_the_renewal_does_not_cover_is_still_stated(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cooldown that expires before the window renews is a SECOND fact — keep it."""
    from command_center import cli

    _agy_snapshot(gemini_pct=1.0, third_party_pct=1.0)
    quota.record_block("agy", blocked_until=int(time.time()) + 900, reason="429", observed_at=0)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert cli.cmd_quota(_quota_args()) == 0
    row = next(
        line for line in capsys.readouterr().out.splitlines() if line.startswith("  ⛔ agy ")
    )
    assert "unblocks in 15m" in row
    assert "renew" in row
