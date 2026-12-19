"""API credits: parsing balance readings, their freshness and the balance state."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from creditsstub import NOW, PRIVATE, TODAY, WORK, _ledger, _quota_args, _quota_lines

from command_center import api_credits, quota


@pytest.fixture(autouse=True)
def _pin_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test gets its own app home, so no real config or snapshot is read."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    home = tmp_path / "claude-home" / "command-center"
    home.mkdir(parents=True, exist_ok=True)
    return home


# ── measured balance (balance_json) ───────────────────────────────────────────

# The reading: 2026-10-16 11:48 local, 12 minutes before NOW.
MEASURED = NOW - 12 * 60


def _balance_file(path: Path, **over: object) -> Path:
    """A ``balance_json`` file shaped like the Console scraper's output."""
    data: dict[str, object] = {
        "schema": 1,
        "status": "ok",
        "error": "",
        "measured_at": MEASURED,
        "checked_at": MEASURED,
        "currency": "USD",
        "purchased_usd": 0.0,
        "promo": [
            {
                "remaining_usd": 185.88,
                "granted_usd": 200.0,
                "expires_at": "2026-11-26T00:00:00Z",
                "granted_at": "2026-10-23T09:12:00Z",
                "name": "API credit (Max)",
            }
        ],
        "cap": {"spent_usd": 153.89, "limit_usd": 500.0, "resets_at": "2026-11-01T00:00:00Z"},
    }
    data.update(over)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_parse_keeps_balance_and_spend_sources_apart() -> None:
    entries = [
        "work=balance_json:~/state/work.json",
        "work=admin_api:~/a.env",
        "private=balance_json:",  # no path: skipped
        "Bad=balance_json:/x.json",
    ]
    balances = api_credits.parse_balance_sources(entries)
    assert balances == {"work": api_credits.BalanceSource("work", "~/state/work.json")}
    # The balance file never counts as a spend source, so the estimate stays available.
    assert api_credits.parse_spend_sources(entries)["work"].kind == "admin_api"


def test_parse_reads_name_and_card_label() -> None:
    parsed = api_credits.parse_api_credits(
        ["work=usd:500,day:20,name:apiwork,label:API TEAM", "x=usd:1,day:1,name:has space"]
    )
    assert parsed["work"].name == "apiwork" and parsed["work"].label == "API TEAM"
    assert "x" not in parsed  # a name with a space is skipped
    status = api_credits.credit_status(parsed["work"], TODAY)
    assert status["name"] == "apiwork" and status["label"] == "API TEAM"


def test_fresh_reading_replaces_the_estimate_and_the_dates(tmp_path: Path) -> None:
    path = _balance_file(tmp_path / "private.json")
    rows = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{path}"], TODAY, now=NOW
    )
    row = rows[0]
    assert row["balance_source"] == "measured" and row["balance_usd"] == 185.88
    assert row["balance_grant_usd"] == 200.0 and round(row["balance_used_pct"], 2) == 7.06
    # The Console's own dates win over the configured day-of-month cycle.
    assert row["expires_on"] == "2026-11-26" and row["granted_on"] == "2026-10-23"
    assert row["cap_spent_usd"] == 153.89 and row["cap_limit_usd"] == 500.0
    assert row["cap_resets_on"] == "2026-11-01" and round(row["cap_used_pct"]) == 31
    # $346.11 of room under the cap > $185.88 of money left: the money runs out first.
    assert row["cap_room_usd"] == 346.11 and row["cap_binds"] is False
    text = api_credits.describe(row, TODAY)
    assert text.startswith("$185.88 of $200 left (Console, measured 12m ago)")
    assert "expires 26.11. (in 41d)" in text and "est." not in text
    cap = api_credits.describe_cap(row, TODAY)
    assert cap.startswith("$153.89 of $500 monthly spend limit") and "not a balance" in cap


def test_stale_or_failed_reading_falls_back_to_the_estimate(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path / "runs.jsonl", [{"ts": "2026-10-10T10:00:00+02:00", "cost_usd": 50}])
    spend = [f"private=runs_jsonl:{ledger}"]
    stale = _balance_file(tmp_path / "stale.json", measured_at=NOW - 10 * 3600)
    row = api_credits.statuses_with_spend(
        [PRIVATE], [*spend, f"private=balance_json:{stale}"], TODAY, now=NOW
    )[0]
    assert row.get("balance_source") == "n/a" and row["balance_usd"] is None
    assert row["est_left_usd"] == 150 and "cap_used_pct" not in row
    assert row["balance_note"] == "Console reading 10h old"
    assert api_credits.describe(row, TODAY).startswith(
        "Console reading 10h old, balance job not running · estimate only: ≈$150 of $200 left"
    )
    # Never read: the status says so, nothing is invented.
    never = _balance_file(tmp_path / "never.json", measured_at=None, status="logged_out")
    row = api_credits.statuses_with_spend(
        [PRIVATE], [*spend, f"private=balance_json:{never}"], TODAY, now=NOW
    )[0]
    assert row["balance_note"] == "Console read failed: logged_out"
    missing = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{tmp_path / 'nope.json'}"], TODAY, now=NOW
    )[0]
    assert missing["balance_note"] == "no Console reading" and missing["balance_usd"] is None


def test_balance_reading_fresh_up_to_nine_hours(tmp_path: Path) -> None:
    """The balance job runs every 4 h: an 8h59m reading is shown, a 9h01m one is stale."""
    assert api_credits.BALANCE_FRESH_SEC == 9 * 3600
    ledger = _ledger(tmp_path / "runs.jsonl", [{"ts": "2026-10-10T10:00:00+02:00", "cost_usd": 50}])
    spend = [f"private=runs_jsonl:{ledger}"]
    fresh = _balance_file(tmp_path / "fresh.json", measured_at=NOW - 9 * 3600 + 60)
    row = api_credits.statuses_with_spend(
        [PRIVATE], [*spend, f"private=balance_json:{fresh}"], TODAY, now=NOW
    )[0]
    assert row.get("balance_source") != "n/a" and row["balance_usd"] is not None
    old = _balance_file(tmp_path / "old.json", measured_at=NOW - 9 * 3600 - 60)
    row = api_credits.statuses_with_spend(
        [PRIVATE], [*spend, f"private=balance_json:{old}"], TODAY, now=NOW
    )[0]
    assert row["balance_usd"] is None and row["balance_note"] == "Console reading 9h old"


def test_failed_latest_attempt_keeps_a_fresh_reading(tmp_path: Path) -> None:
    path = _balance_file(tmp_path / "p.json", status="logged_out")
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{path}"], TODAY, now=NOW
    )[0]
    assert row["balance_source"] == "measured" and row["balance_error"] == "logged_out"
    assert "last read failed: logged_out" in api_credits.describe(row, TODAY)


def test_expired_or_malformed_rows_are_dropped(tmp_path: Path) -> None:
    path = _balance_file(
        tmp_path / "p.json",
        promo=[
            {"remaining_usd": 5, "granted_usd": 10, "expires_at": "2026-10-01T00:00:00Z"},
            {"remaining_usd": "x", "granted_usd": 10, "expires_at": "2026-12-01T00:00:00Z"},
        ],
        cap={"spent_usd": 1, "limit_usd": 0},
    )
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{path}"], TODAY, now=NOW
    )[0]
    assert row["balance_usd"] is None and "cap_used_pct" not in row
    assert row["balance_note"] == "Console shows no current promotional credit"


# ── balance_state: classifying the reading ────────────────────────────────────


def _state_row(tmp_path: Path, name: str = "b.json", **over: object) -> dict[str, Any]:
    """The private row with an estimate and a balance file shaped by *over*."""
    ledger = _ledger(tmp_path / "runs.jsonl", [{"ts": "2026-10-10T10:00:00+02:00", "cost_usd": 50}])
    path = _balance_file(tmp_path / name, **over)
    return api_credits.statuses_with_spend(
        [PRIVATE], [f"private=runs_jsonl:{ledger}", f"private=balance_json:{path}"], TODAY, now=NOW
    )[0]


def test_balance_state_measured_and_measured_failing(tmp_path: Path) -> None:
    row = _state_row(tmp_path)
    assert row["balance_state"] == "measured"
    assert row["balance_status"] == "ok" and row["balance_hint"] == ""
    failing = _state_row(tmp_path, "f.json", status="logged_out", error="log in once")
    assert failing["balance_state"] == "measured_failing"
    assert failing["balance_status"] == "logged_out" and failing["balance_hint"] == "log in once"
    assert failing["balance_source"] == "measured" and failing["balance_error"] == "logged_out"


def test_balance_state_missing_file(tmp_path: Path) -> None:
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{tmp_path / 'nope.json'}"], TODAY, now=NOW
    )[0]
    assert row["balance_state"] == "missing" and "balance_status" not in row
    assert api_credits.describe(row, TODAY).startswith("no Console reading · estimate only: ")


def test_balance_state_absent_without_a_source(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path / "runs.jsonl", [{"ts": "2026-10-10T10:00:00+02:00", "cost_usd": 50}])
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=runs_jsonl:{ledger}"], TODAY, now=NOW
    )[0]
    assert "balance_state" not in row
    assert "estimate only" not in api_credits.describe(row, TODAY)


def test_balance_state_stale_when_the_writer_stopped(tmp_path: Path) -> None:
    row = _state_row(tmp_path, measured_at=NOW - 10 * 3600)
    assert row["balance_state"] == "stale" and row["balance_usd"] is None
    assert api_credits.describe(row, TODAY).startswith(
        "Console reading 10h old, balance job not running · estimate only: ≈$150"
    )


def test_balance_state_logged_out_and_wrong_account(tmp_path: Path) -> None:
    hint = "log in once: ./agent-login.py -g console"
    row = _state_row(tmp_path, measured_at=NOW - 14 * 86400, status="logged_out", error=hint)
    assert row["balance_state"] == "logged_out" and row["balance_usd"] is None
    assert row["balance_status"] == "logged_out" and row["balance_hint"] == hint
    assert row["balance_note"] == "Console reading 14d old, last read failed: logged_out"
    assert api_credits.describe(row, TODAY).startswith(
        "Console logged out, last reading 14d ago · estimate only: ≈$150"
    )
    wrong = _state_row(tmp_path, "w.json", measured_at=NOW - 10 * 3600, status="wrong_account")
    assert wrong["balance_state"] == "logged_out" and wrong["balance_status"] == "wrong_account"
    assert api_credits.describe(wrong, TODAY).startswith(
        "Console wrong account, last reading 10h ago · estimate only: "
    )


def test_balance_state_read_failed(tmp_path: Path) -> None:
    row = _state_row(tmp_path, measured_at=NOW - 10 * 3600, status="browser_down")
    assert row["balance_state"] == "read_failed" and row["balance_status"] == "browser_down"
    assert api_credits.describe(row, TODAY).startswith(
        "Console read failed (browser_down), last reading 10h ago · estimate only: "
    )


def test_balance_state_nine_hour_boundary(tmp_path: Path) -> None:
    edge = _state_row(tmp_path, measured_at=NOW - api_credits.BALANCE_FRESH_SEC)
    assert edge["balance_state"] == "measured"
    past = _state_row(tmp_path, "p.json", measured_at=NOW - api_credits.BALANCE_FRESH_SEC - 1)
    assert past["balance_state"] == "stale"
    out = _state_row(
        tmp_path, "o.json", measured_at=NOW - api_credits.BALANCE_FRESH_SEC - 1, status="logged_out"
    )
    assert out["balance_state"] == "logged_out"


@pytest.mark.parametrize(
    ("status", "state", "sentence"),
    [
        ("logged_out", "logged_out", "Console logged out, no good reading yet"),
        ("wrong_account", "logged_out", "Console wrong account, no good reading yet"),
        ("timeout", "read_failed", "Console read failed (timeout), no good reading yet"),
    ],
)
def test_balance_state_never_good_reading(
    tmp_path: Path, status: str, state: str, sentence: str
) -> None:
    """No ``measured_at`` ever: classified without arithmetic on ``None``, no age shown."""
    row = _state_row(tmp_path, measured_at=None, status=status, error="hint")
    assert row["balance_state"] == state and "balance_age_sec" not in row
    assert row["balance_status"] == status and row["balance_hint"] == "hint"
    assert row["balance_note"] == f"Console read failed: {status}"
    assert api_credits.describe(row, TODAY).startswith(f"{sentence} · estimate only: ")


def test_balance_state_no_promo_carries_a_failing_status(tmp_path: Path) -> None:
    expired = [{"remaining_usd": 5, "granted_usd": 10, "expires_at": "2026-10-01T00:00:00Z"}]
    row = _state_row(tmp_path, promo=expired, status="logged_out", error="log in")
    assert row["balance_state"] == "no_promo"
    assert row["balance_status"] == "logged_out" and row["balance_hint"] == "log in"
    assert row["balance_error"] == "logged_out"
    assert row["balance_note"] == "Console shows no current promotional credit"
    ok = _state_row(tmp_path, "ok.json", promo=expired)
    assert ok["balance_state"] == "no_promo" and "balance_error" not in ok


def test_balance_state_describe_states_its_reason_once(tmp_path: Path) -> None:
    cases: list[tuple[dict[str, object], str]] = [
        ({"measured_at": NOW - 14 * 86400, "status": "logged_out"}, "logged out"),
        ({"measured_at": NOW - 10 * 3600, "status": "wrong_account"}, "wrong account"),
        ({"measured_at": NOW - 10 * 3600, "status": "page_error"}, "page_error"),
        ({"measured_at": None, "status": "busy"}, "busy"),
        ({"measured_at": NOW - 10 * 3600}, "10h old"),
    ]
    for index, (over, reason) in enumerate(cases):
        row = _state_row(tmp_path, f"c{index}.json", **over)
        text = api_credits.describe(row, TODAY)
        assert text.count(reason) == 1, text
        assert text.count("estimate only") == 1, text
        # The balance_note suffix is not appended: the state sentence already says it.
        assert not text.endswith(row["balance_note"]), text
        assert "last read failed" not in text, text
    missing = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{tmp_path / 'nope.json'}"], TODAY, now=NOW
    )[0]
    assert api_credits.describe(missing, TODAY).count("no Console reading") == 1


# Spent $153.89 of a $300 limit: $146.11 of room < $185.88 + $10 of money — the cap binds.
BINDING_CAP = {"spent_usd": 153.89, "limit_usd": 300.0, "resets_at": "2026-11-01T00:00:00Z"}


def test_cap_binds_only_when_its_room_is_smaller_than_the_money(tmp_path: Path) -> None:
    path = _balance_file(tmp_path / "p.json", cap=BINDING_CAP, purchased_usd=10.0)
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{path}"], TODAY, now=NOW
    )[0]
    assert row["cap_room_usd"] == 146.11 and row["cap_binds"] is True
    # Purchased credit counts as money too: with $400 bought the cap binds even at $500.
    rich = _balance_file(tmp_path / "r.json", purchased_usd=400.0)
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{rich}"], TODAY, now=NOW
    )[0]
    assert row["cap_binds"] is True


def test_card_rows_with_a_measured_balance_and_cap(tmp_path: Path) -> None:
    from command_center import usage

    path = _balance_file(tmp_path / "p.json")
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{path}"], TODAY, now=NOW
    )[0]
    # The cap does not bind ($346 of room > $186 of money): no cap row.
    (promo,) = usage.render_api_credit_row(row).plain.splitlines()
    assert promo.startswith("API PROMO: $186 left →26.11.") and promo.endswith("7%")
    labelled = dict(row, label="API MAX")
    assert usage.render_api_credit_row(labelled).plain.startswith("API MAX: $186 left")
    binding = _balance_file(tmp_path / "b.json", cap=BINDING_CAP)
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{binding}"], TODAY, now=NOW
    )[0]
    promo, cap = usage.render_api_credit_row(row).plain.splitlines()
    assert cap.startswith("API cap: $154 of $300 →1.11.") and cap.endswith("51%")
    assert len(promo) == len(cap) == usage._CARD_INNER_WIDTH  # noqa: SLF001


def test_card_row_says_why_the_reading_is_not_used(tmp_path: Path) -> None:
    from command_center import usage

    ledger = _ledger(tmp_path / "runs.jsonl", [{"ts": "2026-10-10T10:00:00+02:00", "cost_usd": 50}])
    stale = _balance_file(tmp_path / "s.json", measured_at=NOW - 10 * 3600)
    row = api_credits.statuses_with_spend(
        [PRIVATE],
        [f"private=runs_jsonl:{ledger}", f"private=balance_json:{stale}"],
        TODAY,
        now=NOW,
    )[0]
    (state,) = usage.render_api_credit_row(row).plain.splitlines()
    assert state == "API PROMO: stale · 10h old"
    assert "$" not in state and "%" not in state


def _promo_lines(tmp_path: Path, name: str = "b.json", **over: object) -> list[str]:
    """The card lines of the private row with a balance file shaped by *over*."""
    from command_center import usage

    row = _state_row(tmp_path, name, **over)
    return usage.render_api_credit_row(row).plain.splitlines()


def _assert_fits(lines: list[str]) -> None:
    from command_center import usage

    assert all(len(line) <= usage._CARD_INNER_WIDTH for line in lines), lines  # noqa: SLF001


def test_promo_row_unusable_states_show_no_figure(tmp_path: Path) -> None:
    hint = "log in once: ./agent-login.py -g console"
    cases: list[tuple[dict[str, object], str]] = [
        (
            {"measured_at": NOW - 14 * 86400, "status": "logged_out", "error": hint},
            "API PROMO: logged out · 14d old",
        ),
        (
            {"measured_at": NOW - 10 * 3600, "status": "browser_down"},
            "API PROMO: read failed · 10h old",
        ),
        ({"measured_at": NOW - 10 * 3600}, "API PROMO: stale · 10h old"),
        ({"measured_at": None, "status": "logged_out"}, "API PROMO: logged out · no data"),
        ({"measured_at": None, "status": "timeout"}, "API PROMO: read failed · no data"),
        (
            {"measured_at": None, "status": "wrong_account"},
            "API PROMO: wrong account · no data",
        ),
    ]
    for index, (over, first) in enumerate(cases):
        lines = _promo_lines(tmp_path, f"u{index}.json", **over)
        assert lines[0] == first, lines
        joined = "\n".join(lines)
        assert "$" not in joined and "%" not in joined and "≈" not in joined, lines
        _assert_fits(lines)
    # The writer's own hint is the grey line, clipped to the card width.
    lines = _promo_lines(
        tmp_path, "h.json", measured_at=NOW - 14 * 86400, status="logged_out", error=hint
    )
    assert len(lines) == 2 and lines[1] == "log in once: ./agent-login.py -g…"
    # No hint: no second line.
    assert len(_promo_lines(tmp_path, "n.json", measured_at=NOW - 10 * 3600)) == 1


def test_promo_row_missing_file_says_no_console_reading(tmp_path: Path) -> None:
    from command_center import usage

    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{tmp_path / 'nope.json'}"], TODAY, now=NOW
    )[0]
    lines = usage.render_api_credit_row(row).plain.splitlines()
    assert lines == ["API PROMO: no Console reading"]
    _assert_fits(lines)


def test_promo_row_wrong_account_keeps_the_agent_hint_unclipped(tmp_path: Path) -> None:
    lines = _promo_lines(
        tmp_path,
        measured_at=NOW - 10 * 3600,
        status="wrong_account",
        error="agent: -L console-private",
    )
    assert lines == ["API PROMO: wrong account · 10h old", "agent: -L console-private"]
    _assert_fits(lines)


def test_promo_row_long_label_is_clipped_with_an_ellipsis(tmp_path: Path) -> None:
    from command_center import usage

    row = dict(
        _state_row(tmp_path, measured_at=NOW - 14 * 86400, status="logged_out"),
        label="API PROMO MAX LONG",
    )
    (line,) = usage.render_api_credit_row(row).plain.splitlines()
    assert len(line) <= usage._CARD_INNER_WIDTH and line.endswith("…")  # noqa: SLF001


def test_promo_row_unusable_state_without_expires_on_is_not_first_grant(tmp_path: Path) -> None:
    from command_center import usage

    row = dict(
        _state_row(tmp_path, measured_at=NOW - 14 * 86400, status="logged_out"),
        next_grant_on="2026-12-01",
    )
    row.pop("expires_on", None)
    lines = usage.render_api_credit_row(row).plain.splitlines()
    assert lines == ["API PROMO: logged out · 14d old"]
    assert "first grant" not in usage.render_api_credit_row(row).plain


def test_promo_row_measured_failing_keeps_the_bar_and_adds_a_failure_line(
    tmp_path: Path,
) -> None:
    lines = _promo_lines(tmp_path, status="logged_out", measured_at=NOW - 3600)
    assert lines[0].startswith("API PROMO: $186 left →26.11.") and lines[0].endswith("7%")
    assert lines[1] == "Console logged_out · figure 1h old" and len(lines) == 2
    _assert_fits(lines)


def test_promo_row_no_promo_with_failing_status_shows_the_failure_line(tmp_path: Path) -> None:
    expired = [{"remaining_usd": 5, "granted_usd": 10, "expires_at": "2026-10-01T00:00:00Z"}]
    lines = _promo_lines(tmp_path, promo=expired, status="logged_out")
    assert lines[-1] == "Console logged_out" and lines.count("Console logged_out") == 1
    _assert_fits(lines[-1:])
    # With an ok status the rendering is today's: no failure line.
    ok = _promo_lines(tmp_path, "ok.json", promo=expired)
    assert not any(line.startswith("Console logged_out") for line in ok)


def test_promo_row_without_balance_json_keeps_the_estimate_bar(tmp_path: Path) -> None:
    from command_center import usage

    ledger = _ledger(tmp_path / "runs.jsonl", [{"ts": "2026-10-10T10:00:00+02:00", "cost_usd": 50}])
    row = api_credits.statuses_with_spend(
        [PRIVATE], [f"private=runs_jsonl:{ledger}"], TODAY, now=NOW
    )[0]
    assert "balance_state" not in row
    (line,) = usage.render_api_credit_row(row).plain.splitlines()
    assert line.startswith("API PROMO: ≈$150 left →26.10.") and line.endswith("%")


def test_report_draws_measured_and_cap_rows(
    _pin_home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from command_center import cli

    path = _balance_file(tmp_path / "p.json", cap=BINDING_CAP)
    (_pin_home / "config.toml").write_text(
        'claude_accounts = ["private=/tmp/x-private", "work=/tmp/x-work"]\n'
        f'claude_api_credits = ["{PRIVATE},name:apipriv", {json.dumps(WORK)}]\n'
        f'claude_api_credit_spend = ["private=balance_json:{path}"]\n',
        encoding="utf-8",
    )
    lines = _quota_lines(monkeypatch, capsys)
    promo = next(line for line in lines if line.lstrip().startswith("apipriv ") and " api " in line)
    assert "API PROMO" in promo and "≈" not in promo
    assert "$185.88 of $200 left (Console, measured 12m ago)" in promo
    assert "12m" in promo
    cap = next(line for line in lines if "apipriv cap" in line)
    assert "api cap" in cap and "API cap" in cap and "51%" in cap
    # Both rows start their name in the same column.
    assert promo.index("apipriv") == cap.index("apipriv")
    snap = json.loads(json.dumps(quota.snapshot(now=NOW)))
    row = snap["api_credits"][0]
    assert row["balance_usd"] == 185.88 and row["name"] == "apipriv"
    # A cap that does not bind draws no row.
    _balance_file(path)
    assert cli.cmd_quota(_quota_args(no_bars=False)) == 0
    assert "apipriv cap" not in capsys.readouterr().out


def _credit_line(row: dict[str, Any], *, bars: bool = True) -> str:
    """The ``ccc quota`` table row of one API-credit *row* (the dim intro line dropped)."""
    from command_center import cli

    lines = cli._api_credit_lines(  # noqa: SLF001
        {"api_credits": [row]},
        NOW,
        width=20,
        age_w=8,
        bars=bars,
        color=False,
        colorable=False,
    )
    assert len(lines) == 2, lines
    return lines[1]


def _after_name(line: str) -> str:
    """The row from its state column on (the private account's name and padding cut)."""
    return line.split("claude:private", 1)[1].lstrip()


def _assert_no_bar(line: str) -> None:
    from command_center import usage

    glyphs = (usage._BAR_FILL_GLYPH, usage._BAR_TRACK_GLYPH, usage.BAR_PAD)  # noqa: SLF001
    assert not any(glyph in line for glyph in glyphs), line
    assert "%" not in line and "API n/a" not in line and "API PROMO" not in line, line
    # The renew column is blank: the config's expiry is as untrusted as the estimate.
    assert "renew" not in line and "26.10." not in line.split("estimate only")[0], line
    assert line.count("estimate only") == 1, line


@pytest.mark.parametrize(
    ("over", "word", "age"),
    [
        (
            {"measured_at": NOW - 14 * 86400, "status": "logged_out", "error": "hint"},
            "logged out",
            "14d",
        ),
        ({"measured_at": NOW - 10 * 3600, "status": "wrong_account"}, "wrong acct", "10h"),
        ({"measured_at": NOW - 10 * 3600, "status": "browser_down"}, "read fail", "10h"),
        ({"measured_at": NOW - 10 * 3600}, "stale", "10h"),
        ({"measured_at": None, "status": "logged_out"}, "logged out", "—"),
        ({"measured_at": None, "status": "timeout"}, "read fail", "—"),
    ],
)
def test_credit_lines_unusable_state_shows_no_bar_and_no_renew(
    tmp_path: Path, over: dict[str, object], word: str, age: str
) -> None:
    from command_center import cli

    row = _state_row(tmp_path, "b.json", **over)
    line = _credit_line(row)
    _assert_no_bar(line)
    assert _after_name(line).startswith(f"{word:<10} {age}"), line
    assert line.endswith(api_credits.describe(row, TODAY)), line
    # The blank bar keeps the bar columns' width, so the renew and detail columns line up.
    plain = _credit_line(row, bars=False)
    _assert_no_bar(plain)
    assert len(line) - len(plain) == cli._BAR_SPAN_WIDTH + 1  # noqa: SLF001


def test_credit_lines_missing_file_says_no_reading(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path / "runs.jsonl", [{"ts": "2026-10-10T10:00:00+02:00", "cost_usd": 50}])
    row = api_credits.statuses_with_spend(
        [PRIVATE],
        [f"private=runs_jsonl:{ledger}", f"private=balance_json:{tmp_path / 'nope.json'}"],
        TODAY,
        now=NOW,
    )[0]
    line = _credit_line(row)
    _assert_no_bar(line)
    assert _after_name(line).startswith("no reading —"), line
    estimate = api_credits._describe_estimate(row, TODAY)  # noqa: SLF001
    assert line.endswith(f"no Console reading · estimate only: {estimate}"), line


def test_credit_lines_measured_row_is_unchanged(tmp_path: Path) -> None:
    from command_center import usage

    row = _state_row(tmp_path)
    assert row["balance_state"] == "measured"
    line = _credit_line(row)
    assert _after_name(line).startswith("api        12m"), line
    assert "API PROMO" in line and "7%" in line and usage._BAR_TRACK_GLYPH in line  # noqa: SLF001
    assert "renew " in line and "estimate only" not in line
    # A failing latest attempt on a fresh reading still draws the measured bar.
    failing = _credit_line(_state_row(tmp_path, "f.json", status="logged_out"))
    assert _after_name(failing).startswith("api ") and "7%" in failing and "renew " in failing


CLOUD = {
    "remaining_usd": 118.4,
    "granted_usd": 250.0,
    "expires_at": "2026-11-05T07:59:00Z",
    "measured_at": MEASURED,
}


def _cloud_row(tmp_path: Path, **over: object) -> dict[str, Any]:
    path = _balance_file(tmp_path / "c.json", **over)
    return api_credits.statuses_with_spend(
        [PRIVATE], [f"private=balance_json:{path}"], TODAY, now=NOW
    )[0]


def test_cloud_credit_present_absent_stale_expired(tmp_path: Path) -> None:
    row = _cloud_row(tmp_path, cloud_credit=CLOUD)
    assert row["cloud_left_usd"] == 118.4 and row["cloud_granted_usd"] == 250.0
    assert round(row["cloud_used_pct"], 1) == 52.6 and row["cloud_expires_on"] == "2026-11-05"
    assert row["cloud_age_sec"] == 12 * 60
    text = api_credits.describe_cloud(row, TODAY)
    assert text.startswith("$118.40 of $250 left (claude.ai, measured 12m ago)")
    assert "expires 5.11. (in 20d)" in text
    # No credit (null, or the key of an older writer missing): no cloud_* field at all.
    for over in ({"cloud_credit": None}, {}):
        assert not [k for k in _cloud_row(tmp_path, **over) if k.startswith("cloud_")]
    # Its own reading aged out (the claude.ai read kept failing), or the credit expired.
    old = dict(CLOUD, measured_at=NOW - 10 * 3600)
    assert "cloud_left_usd" not in _cloud_row(tmp_path, cloud_credit=old)
    gone = dict(CLOUD, expires_at="2026-10-01T00:00:00Z")
    assert "cloud_left_usd" not in _cloud_row(tmp_path, cloud_credit=gone)
    # Unusable figures are dropped, never half-drawn.
    for bad in (dict(CLOUD, granted_usd=0), dict(CLOUD, remaining_usd="x"), "x"):
        assert "cloud_left_usd" not in _cloud_row(tmp_path, cloud_credit=bad)
    # A stale Console reading shows no cloud row either (the same freshness rule).
    assert "cloud_left_usd" not in _cloud_row(
        tmp_path, cloud_credit=CLOUD, measured_at=NOW - 10 * 3600
    )


def test_card_draws_the_cloud_bar_under_the_promo_bar(tmp_path: Path) -> None:
    from command_center import usage

    row = _cloud_row(tmp_path, cloud_credit=CLOUD)
    promo, cloud = usage.render_api_credit_row(row).plain.splitlines()
    assert promo.startswith("API PROMO: $186 left →26.11.")
    assert cloud.startswith("CLOUD: $118 left →5.11.") and cloud.endswith("53%")
    assert len(promo) == len(cloud) == usage._CARD_INNER_WIDTH  # noqa: SLF001
    # Order with a binding cap: promo, cloud, cap.
    binding = _cloud_row(tmp_path, cloud_credit=CLOUD, cap=BINDING_CAP)
    lines = usage.render_api_credit_row(binding).plain.splitlines()
    assert [ln.split(":")[0] for ln in lines] == ["API PROMO", "CLOUD", "API cap"]
    # Without the credit the card is the old one.
    assert len(usage.render_api_credit_row(_cloud_row(tmp_path)).plain.splitlines()) == 1


def test_report_draws_the_cloud_row(
    _pin_home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from command_center import cli

    path = _balance_file(tmp_path / "p.json", cloud_credit=CLOUD)
    (_pin_home / "config.toml").write_text(
        'claude_accounts = ["private=/tmp/x-private", "work=/tmp/x-work"]\n'
        f'claude_api_credits = ["{PRIVATE},name:apipriv", {json.dumps(WORK)}]\n'
        f'claude_api_credit_spend = ["private=balance_json:{path}"]\n',
        encoding="utf-8",
    )
    lines = _quota_lines(monkeypatch, capsys)
    promo = next(line for line in lines if line.lstrip().startswith("apipriv ") and " api " in line)
    cloud = next(line for line in lines if "apipriv cloud" in line)
    assert "api cloud" in cloud and "CLOUD" in cloud and "53%" in cloud
    assert "$118.40 of $250 left (claude.ai, measured 12m ago)" in cloud
    assert promo.index("apipriv") == cloud.index("apipriv")
    # No credit → no row.
    _balance_file(path)
    assert cli.cmd_quota(_quota_args(no_bars=False)) == 0
    assert "apipriv cloud" not in capsys.readouterr().out
    snap = json.loads(json.dumps(quota.snapshot(now=NOW)))
    assert "api_credits" in snap
